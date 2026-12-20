from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import r2_maven  # noqa: E402


class FakeR2State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.objects: dict[str, dict[str, object]] = {}
        self.puts: list[tuple[str, dict[str, str]]] = []

    def seed(self, key: str, body: bytes) -> str:
        etag = f'"{hashlib.md5(body).hexdigest()}"'
        self.objects[key] = {"body": body, "etag": etag, "headers": {}}
        return etag


def _make_handler(state: FakeR2State, bucket: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            pass

        def _parse_key(self) -> str:
            path = unquote(urlparse(self.path).path)
            prefix = f"/{bucket}"
            assert path.startswith(prefix), f"unexpected path {path}"
            return path[len(prefix) :].lstrip("/")

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if qs.get("list-type") == ["2"]:
                prefix = qs.get("prefix", [""])[0]
                with state.lock:
                    keys = sorted(k for k in state.objects if k.startswith(prefix))
                items = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in keys)
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    "<IsTruncated>false</IsTruncated>"
                    f"{items}</ListBucketResult>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(xml)))
                self.end_headers()
                self.wfile.write(xml)
                return

            key = self._parse_key()
            with state.lock:
                obj = state.objects.get(key)
            if obj is None:
                self.send_response(404)
                self.end_headers()
                return
            body: bytes = obj["body"]  # type: ignore[assignment]
            self.send_response(200)
            self.send_header("ETag", str(obj["etag"]))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:
            key = self._parse_key()
            with state.lock:
                obj = state.objects.get(key)
            if obj is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("ETag", str(obj["etag"]))
            self.end_headers()

        def do_PUT(self) -> None:
            key = self._parse_key()
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            auth = self.headers.get("Authorization", "")
            assert auth.startswith("AWS4-HMAC-SHA256 "), f"missing SigV4 header: {auth}"
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                existing = state.objects.get(key)
                if hdrs.get("if-none-match") == "*" and existing is not None:
                    self.send_response(412)
                    self.end_headers()
                    return
                if "if-match" in hdrs:
                    if existing is None or existing["etag"] != hdrs["if-match"]:
                        self.send_response(412)
                        self.end_headers()
                        return
                etag = f'"{hashlib.md5(body).hexdigest()}"'
                state.objects[key] = {"body": body, "etag": etag, "headers": hdrs}
                state.puts.append((key, hdrs))
            self.send_response(200)
            self.send_header("ETag", etag)
            self.end_headers()

    return Handler


class R2MavenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = FakeR2State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state, "maven"))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.client = r2_maven.R2Client(
            endpoint=f"http://{host}:{port}",
            bucket="maven",
            access_key_id="test-key",
            secret_access_key="test-secret",
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_pull_and_upload_lifecycle(self) -> None:
        # Existing artifacts in R2: one that will be updated, one untouched.
        old_meta = b"<metadata><versions><version>0.1.0</version></versions></metadata>"
        untouched_meta = b"<metadata><versions><version>1.0.0</version></versions></metadata>"
        old_etag = self.state.seed("dev/edde746/lib-a/maven-metadata.xml", old_meta)
        self.state.seed("dev/edde746/lib-a/0.1.0/lib-a-0.1.0.jar", b"old-jar")
        self.state.seed("dev/edde746/lib-b/maven-metadata.xml", untouched_meta)

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            summary = Path(tmp) / "summary.md"
            r2_maven.pull_metadata(self.client, stage, "dev/", workers=4)

            # Only maven-metadata.xml files are pulled, not old jars.
            self.assertTrue((stage / "dev/edde746/lib-a/maven-metadata.xml").is_file())
            self.assertTrue((stage / "dev/edde746/lib-b/maven-metadata.xml").is_file())
            self.assertFalse((stage / "dev/edde746/lib-a/0.1.0/lib-a-0.1.0.jar").exists())

            # Simulate Gradle publishing lib-a 0.2.0 and brand-new lib-c 0.1.0.
            (stage / "dev/edde746/lib-a/0.2.0").mkdir(parents=True)
            (stage / "dev/edde746/lib-a/0.2.0/lib-a-0.2.0.jar").write_bytes(b"new-jar")
            (stage / "dev/edde746/lib-a/0.2.0/lib-a-0.2.0.pom").write_bytes(b"<project/>")
            new_meta = b"<metadata><versions><version>0.1.0</version><version>0.2.0</version></versions></metadata>"
            (stage / "dev/edde746/lib-a/maven-metadata.xml").write_bytes(new_meta)
            (stage / "dev/edde746/lib-a/maven-metadata.xml.sha256").write_bytes(b"abc")

            (stage / "dev/edde746/lib-c/0.1.0").mkdir(parents=True)
            (stage / "dev/edde746/lib-c/0.1.0/lib-c-0.1.0.aar").write_bytes(b"new-aar")
            (stage / "dev/edde746/lib-c/maven-metadata.xml").write_bytes(b"<metadata/>")

            prev_summary = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            try:
                arts, metas = r2_maven.upload_release(
                    self.client, stage, "dev/", workers=4, summary_title="v0.2.0"
                )
            finally:
                if prev_summary is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = prev_summary

            self.assertEqual(
                arts,
                [
                    "dev/edde746/lib-a/0.2.0/lib-a-0.2.0.jar",
                    "dev/edde746/lib-a/0.2.0/lib-a-0.2.0.pom",
                    "dev/edde746/lib-c/0.1.0/lib-c-0.1.0.aar",
                ],
            )
            self.assertEqual(
                metas,
                [
                    "dev/edde746/lib-a/maven-metadata.xml",
                    "dev/edde746/lib-a/maven-metadata.xml.sha256",
                    "dev/edde746/lib-c/maven-metadata.xml",
                ],
            )
            # Untouched lib-b metadata was never uploaded.
            put_keys = [k for k, _ in self.state.puts]
            self.assertNotIn("dev/edde746/lib-b/maven-metadata.xml", put_keys)
            # All versioned artifacts were uploaded BEFORE any maven-metadata.xml.
            first_meta_idx = min(i for i, k in enumerate(put_keys) if "maven-metadata.xml" in k)
            self.assertEqual(first_meta_idx, 3)

            hdrs_by_key = dict(self.state.puts)
            self.assertEqual(
                hdrs_by_key["dev/edde746/lib-a/0.2.0/lib-a-0.2.0.jar"]["cache-control"],
                r2_maven.IMMUTABLE_CACHE_CONTROL,
            )
            self.assertEqual(
                hdrs_by_key["dev/edde746/lib-a/0.2.0/lib-a-0.2.0.jar"]["if-none-match"], "*"
            )
            self.assertEqual(
                hdrs_by_key["dev/edde746/lib-a/maven-metadata.xml"]["cache-control"],
                r2_maven.METADATA_CACHE_CONTROL,
            )
            self.assertEqual(
                hdrs_by_key["dev/edde746/lib-a/maven-metadata.xml"]["if-match"], old_etag
            )
            self.assertEqual(
                hdrs_by_key["dev/edde746/lib-c/maven-metadata.xml"]["if-none-match"], "*"
            )
            self.assertIn("v0.2.0", summary.read_text(encoding="utf-8"))

    def test_refuses_to_overwrite_existing_version(self) -> None:
        self.state.seed("dev/edde746/lib-a/0.1.0/lib-a-0.1.0.jar", b"already-published")
        self.state.seed("dev/edde746/lib-a/maven-metadata.xml", b"<old/>")

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            r2_maven.pull_metadata(self.client, stage, "dev/", workers=2)
            (stage / "dev/edde746/lib-a/0.1.0").mkdir(parents=True)
            (stage / "dev/edde746/lib-a/0.1.0/lib-a-0.1.0.jar").write_bytes(b"tampered")
            (stage / "dev/edde746/lib-a/maven-metadata.xml").write_bytes(b"<changed/>")

            with self.assertRaises(SystemExit) as ctx:
                r2_maven.upload_release(self.client, stage, "dev/", workers=2)
            self.assertEqual(ctx.exception.code, 1)
            # Metadata must NOT have been updated after artifact conflict.
            self.assertEqual(
                self.state.objects["dev/edde746/lib-a/maven-metadata.xml"]["body"], b"<old/>"
            )


if __name__ == "__main__":
    unittest.main()
