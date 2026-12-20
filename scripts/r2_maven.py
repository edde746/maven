#!/usr/bin/env python3
"""Zero-dependency Cloudflare R2 publisher for a static Maven repository.

Workflow:
  1. `pull-metadata --dir <stage>`: downloads every `*/maven-metadata.xml` from R2 into
     `<stage>` and records each file's ETag and SHA-256 in `<stage>/.r2-metadata-state.json`.
  2. Gradle publishes into `<stage>`, merging new versions into `maven-metadata.xml` and
     writing checksums and signatures alongside them.
  3. `upload --dir <stage>`:
     - Uploads all non-metadata files first with `If-None-Match: *` and
       `Cache-Control: public, max-age=31536000, immutable`. R2 rejects overwrites
       atomically with HTTP 412.
     - Uploads only new or modified `maven-metadata.xml` files (using `If-Match` against
       the pulled ETag, or `If-None-Match: *` for brand-new artifacts) and their sibling
       checksum/signature files last, with `Cache-Control: no-cache`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import ssl
import sys
import time
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET

STATE_FILENAME = ".r2-metadata-state.json"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
METADATA_CACHE_CONTROL = "no-cache"


class S3Error(RuntimeError):
    def __init__(self, status: int, method: str, key: str, body: str) -> None:
        self.status = status
        self.method = method
        self.key = key
        self.body = body
        super().__init__(f"S3 {method} /{key} failed with HTTP {status}: {body[:400]}")


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _content_type(path: Path) -> str:
    name = path.name
    if name.endswith((".xml", ".pom")):
        return "application/xml"
    if name.endswith((".module", ".json")):
        return "application/json"
    if name.endswith((".md5", ".sha1", ".sha256", ".sha512", ".asc", ".txt")):
        return "text/plain; charset=utf-8"
    if name.endswith(".jar"):
        return "application/java-archive"
    return "application/octet-stream"


def _is_metadata_file(path: Path) -> bool:
    return path.name == "maven-metadata.xml" or path.name.startswith("maven-metadata.xml.")


class R2Client:
    """Minimal SigV4 S3 client using only the Python standard library."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        timeout: int = 120,
        max_attempts: int = 5,
    ) -> None:
        parsed = urlparse(endpoint.rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid R2 endpoint URL: {endpoint!r}")
        self.scheme = parsed.scheme
        self.host = parsed.netloc
        self.hostname = parsed.hostname or parsed.netloc
        self.port = parsed.port
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.region = region
        self.timeout = timeout
        self.max_attempts = max_attempts
        self._ssl_ctx = ssl.create_default_context() if self.scheme == "https" else None

    def _signed_headers(
        self,
        method: str,
        canonical_uri: str,
        query: dict[str, str],
        extra_headers: dict[str, str],
        payload_sha256: str,
    ) -> dict[str, str]:
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")

        headers: dict[str, str] = {
            "host": self.host,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
        }
        for k, v in extra_headers.items():
            headers[k.lower()] = v.strip()

        sorted_keys = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_query = "&".join(
            f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
            for k, v in sorted(query.items())
        )
        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                payload_sha256,
            ]
        )

        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )

        k_date = _sign(("AWS4" + self.secret_access_key).encode("utf-8"), date_stamp)
        k_region = _sign(k_date, self.region)
        k_service = _sign(k_region, "s3")
        k_signing = _sign(k_service, "aws4_request")
        signature = hmac.new(
            k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return headers

    def _raw_request(
        self,
        method: str,
        key: str = "",
        query: dict[str, str] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        query = query or {}
        extra_headers = extra_headers or {}
        canonical_uri = f"/{quote(self.bucket, safe='-_.~')}"
        if key:
            canonical_uri += "/" + quote(key, safe="/-_.~")
        target = canonical_uri
        if query:
            qs = "&".join(
                f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
                for k, v in sorted(query.items())
            )
            target = f"{canonical_uri}?{qs}"

        payload_sha256 = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
        req_headers = self._signed_headers(
            method, canonical_uri, query, extra_headers, payload_sha256
        )
        if body or method == "PUT":
            req_headers["content-length"] = str(len(body))

        if self.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.hostname, self.port, timeout=self.timeout, context=self._ssl_ctx
            )
        else:
            conn = http.client.HTTPConnection(
                self.hostname, self.port, timeout=self.timeout
            )
        try:
            conn.request(method, target, body=body if method == "PUT" else None, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def request(
        self,
        method: str,
        key: str = "",
        query: dict[str, str] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        last_exc: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                status, headers, data = self._raw_request(
                    method, key=key, query=query, body=body, extra_headers=extra_headers
                )
            except (OSError, http.client.HTTPException) as exc:
                last_exc = exc
                if attempt + 1 < self.max_attempts:
                    time.sleep(min(2**attempt * 0.5, 10.0))
                    continue
                raise

            if status in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                time.sleep(min(2**attempt * 0.5, 10.0))
                continue
            return status, headers, data

        assert last_exc is not None
        raise last_exc

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        token: str | None = None
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            status, _, data = self.request("GET", query=query)
            if status != 200:
                raise S3Error(status, "GET", f"?prefix={prefix}", data.decode("utf-8", "replace"))
            root = ET.fromstring(data)
            ns = ""
            if root.tag.startswith("{"):
                ns = root.tag.split("}", 1)[0] + "}"
            for content in root.findall(f"{ns}Contents"):
                key_el = content.find(f"{ns}Key")
                if key_el is not None and key_el.text:
                    keys.append(key_el.text)
            truncated = root.findtext(f"{ns}IsTruncated") == "true"
            token = root.findtext(f"{ns}NextContinuationToken")
            if not truncated or not token:
                break
        return keys

    def get_object(self, key: str) -> tuple[bytes, str]:
        status, headers, data = self.request("GET", key=key)
        if status != 200:
            raise S3Error(status, "GET", key, data.decode("utf-8", "replace"))
        return data, headers.get("etag", "")

    def head_object(self, key: str) -> tuple[int, dict[str, str]]:
        status, headers, _ = self.request("HEAD", key=key)
        return status, headers

    def put_object(
        self,
        key: str,
        body: bytes,
        content_type: str,
        cache_control: str,
        if_none_match: str | None = None,
        if_match: str | None = None,
    ) -> None:
        headers = {
            "content-type": content_type,
            "cache-control": cache_control,
        }
        if if_none_match is not None:
            headers["if-none-match"] = if_none_match
        if if_match is not None:
            headers["if-match"] = if_match

        expected_md5 = hashlib.md5(body).hexdigest()
        last_exc: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                status, _, data = self._raw_request(
                    "PUT", key=key, body=body, extra_headers=headers
                )
            except (OSError, http.client.HTTPException) as exc:
                last_exc = exc
                if attempt + 1 < self.max_attempts:
                    time.sleep(min(2**attempt * 0.5, 10.0))
                    continue
                raise

            if status in (200, 201, 204):
                return
            if status == 412 and if_none_match == "*" and attempt > 0:
                # A previous attempt may have timed out after committing; accept only if
                # the object now in R2 matches our exact bytes.
                head_status, head_headers = self.head_object(key)
                if head_status == 200 and head_headers.get("etag", "").strip('"') == expected_md5:
                    return
            if status in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                time.sleep(min(2**attempt * 0.5, 10.0))
                continue
            raise S3Error(status, "PUT", key, data.decode("utf-8", "replace"))

        assert last_exc is not None
        raise last_exc


def _client_from_env() -> R2Client:
    missing = [
        name
        for name in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"Missing required environment variables: {', '.join(missing)}")
    return R2Client(
        endpoint=os.environ["R2_ENDPOINT"],
        bucket=os.environ.get("R2_BUCKET", "maven") or "maven",
        access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
    )


def pull_metadata(client: R2Client, stage_dir: Path, prefix: str, workers: int) -> None:
    stage_dir.mkdir(parents=True, exist_ok=True)
    keys = [
        k
        for k in client.list_keys(prefix)
        if k == "maven-metadata.xml" or k.endswith("/maven-metadata.xml")
    ]
    state: dict[str, dict[str, str]] = {}

    def fetch_one(key: str) -> tuple[str, bytes, str]:
        data, etag = client.get_object(key)
        return key, data, etag

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(fetch_one, k) for k in keys]
        for fut in as_completed(futs):
            key, data, etag = fut.result()
            dest = stage_dir / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            state[key] = {
                "etag": etag,
                "sha256": hashlib.sha256(data).hexdigest(),
            }

    state_path = stage_dir / STATE_FILENAME
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Pulled {len(state)} maven-metadata.xml files from s3://{client.bucket}/{prefix}")


def upload_release(
    client: R2Client,
    stage_dir: Path,
    prefix: str,
    workers: int,
    summary_title: str | None = None,
) -> tuple[list[str], list[str]]:
    state_path = stage_dir / STATE_FILENAME
    if not state_path.is_file():
        raise SystemExit(f"Missing {state_path}: run pull-metadata before Gradle publish")
    state: dict[str, dict[str, str]] = json.loads(state_path.read_text(encoding="utf-8"))

    scan_root = stage_dir / prefix.rstrip("/") if prefix else stage_dir
    if not scan_root.is_dir():
        raise SystemExit(f"Nothing to publish: {scan_root} does not exist")

    all_files = sorted(
        p for p in scan_root.rglob("*") if p.is_file() and p.name != STATE_FILENAME
    )
    artifacts = [p for p in all_files if not _is_metadata_file(p)]
    if not artifacts:
        raise SystemExit(f"Nothing to publish: no versioned artifact files under {scan_root}")

    # Phase 1: upload immutable versioned artifact files with If-None-Match: *.
    uploaded_artifacts: list[str] = []
    conflicts: list[str] = []

    def upload_artifact(path: Path) -> str:
        key = path.relative_to(stage_dir).as_posix()
        client.put_object(
            key=key,
            body=path.read_bytes(),
            content_type=_content_type(path),
            cache_control=IMMUTABLE_CACHE_CONTROL,
            if_none_match="*",
        )
        return key

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(upload_artifact, p): p for p in artifacts}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                uploaded_artifacts.append(fut.result())
            except S3Error as exc:
                if exc.status == 412:
                    conflicts.append(p.relative_to(stage_dir).as_posix())
                else:
                    raise

    if conflicts:
        conflicts.sort()
        print("::error::Refusing to overwrite already-published files:", file=sys.stderr)
        for key in conflicts:
            print(f"  {key}", file=sys.stderr)
        raise SystemExit(1)

    uploaded_artifacts.sort()

    # Phase 2: upload only new or modified maven-metadata.xml files and their sibling
    # checksums/signatures, after every artifact is safely in R2.
    metadata_xmls = sorted(p for p in all_files if p.name == "maven-metadata.xml")
    uploaded_metadata: list[str] = []

    for meta_path in metadata_xmls:
        key = meta_path.relative_to(stage_dir).as_posix()
        body = meta_path.read_bytes()
        sha256 = hashlib.sha256(body).hexdigest()
        prev = state.get(key)
        if prev is not None and prev.get("sha256") == sha256:
            continue

        if prev is not None and prev.get("etag"):
            client.put_object(
                key=key,
                body=body,
                content_type=_content_type(meta_path),
                cache_control=METADATA_CACHE_CONTROL,
                if_match=prev["etag"],
            )
        else:
            client.put_object(
                key=key,
                body=body,
                content_type=_content_type(meta_path),
                cache_control=METADATA_CACHE_CONTROL,
                if_none_match="*",
            )
        uploaded_metadata.append(key)

        siblings = sorted(
            p
            for p in meta_path.parent.iterdir()
            if p.is_file() and p.name.startswith("maven-metadata.xml.")
        )
        for sib in siblings:
            sib_key = sib.relative_to(stage_dir).as_posix()
            client.put_object(
                key=sib_key,
                body=sib.read_bytes(),
                content_type=_content_type(sib),
                cache_control=METADATA_CACHE_CONTROL,
            )
            uploaded_metadata.append(sib_key)

    print(
        f"Uploaded {len(uploaded_artifacts)} artifact files and "
        f"{len(uploaded_metadata)} metadata files to s3://{client.bucket}/"
    )

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            if summary_title:
                f.write(f"{summary_title}\n")
            f.write("```\n")
            for key in uploaded_artifacts:
                f.write(f"{key}\n")
            f.write("```\n")

    return uploaded_artifacts, uploaded_metadata


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Publish staged Maven artifacts to Cloudflare R2.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pull = sub.add_parser("pull-metadata", help="Download existing maven-metadata.xml files.")
    p_pull.add_argument("--dir", required=True, type=Path, help="Local Maven staging directory.")
    p_pull.add_argument("--prefix", default="dev/", help="Bucket key prefix (default: dev/).")
    p_pull.add_argument("--workers", type=int, default=16)

    p_up = sub.add_parser("upload", help="Upload new versioned files and updated metadata.")
    p_up.add_argument("--dir", required=True, type=Path, help="Local Maven staging directory.")
    p_up.add_argument("--prefix", default="dev/", help="Bucket key prefix (default: dev/).")
    p_up.add_argument("--workers", type=int, default=16)
    p_up.add_argument("--summary-title", default=None, help="Heading for GITHUB_STEP_SUMMARY.")

    args = parser.parse_args(argv)
    client = _client_from_env()
    if args.command == "pull-metadata":
        pull_metadata(client, args.dir, args.prefix, args.workers)
    elif args.command == "upload":
        upload_release(client, args.dir, args.prefix, args.workers, args.summary_title)


if __name__ == "__main__":
    main()
