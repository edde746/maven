# maven

The Maven repository of edde746's Kotlin libraries (`dev.edde746:*` and their Gradle plugins), hosted on Cloudflare R2
and served at **https://maven.edde746.dev/**.

| Source | What it publishes |
|---|---|
| [kmp-kit](https://github.com/edde746/kmp-kit) | `desktop-platform`, `wayland-touch`, `trackers`, `compose-focus`, the `dev.edde746.strings` plugin |
| [mpv-build](https://github.com/edde746/mpv-build) | `mpv-engine-core`, `mpv-engine-desktop`, `mpv-engine-android`, `mpv-android`, the `dev.edde746.mpv-artifacts` plugin |
| [compose-dcomp](https://github.com/edde746/compose-dcomp) | `compose-dcomp-*` native Compose Multiplatform window host libraries |

Each source's release workflow publishes a tagged version directly to the `maven` R2 bucket using this repository's
composite actions (`pull-metadata/` and `upload/`) and never replaces a published file; nothing is published by hand.
Every file is signed (`.asc`) by the key `35D926AB946847B2`. Releases publish no javadoc jars (only Maven Central asks
for them); the earliest versions copied from Maven Central still have them.

## Using it

In `settings.gradle.kts`, so `dev.edde746` artifacts come only from here:

```kotlin
pluginManagement {
    repositories {
        exclusiveContent {
            forRepository { maven("https://maven.edde746.dev/") }
            // The plugins' markers are in dev.edde746.<plugin>, their implementations in dev.edde746.
            filter { includeGroupByRegex("""dev\.edde746(\..+)?""") }
        }
        gradlePluginPortal()
    }
}

dependencyResolutionManagement {
    repositories {
        exclusiveContent {
            forRepository { maven("https://maven.edde746.dev/") }
            filter { includeGroup("dev.edde746") }
        }
        mavenCentral()
    }
}
```

## How publishing works

This repository holds the zero-dependency Python uploader ([`scripts/r2_maven.py`](scripts/r2_maven.py)) and two
composite GitHub Actions used by the release workflows:

1. **`edde746/maven/pull-metadata`** downloads only existing `*/maven-metadata.xml` files from R2 into a temporary
   staging directory and records each file's ETag and SHA-256.
2. Gradle runs `./gradlew publishAllPublicationsToMavenRepository -PmavenRepo=<stage>`, signing every file and merging
   the new version into each module's `maven-metadata.xml` (and regenerating `.md5`, `.sha1`, `.sha256`, `.sha512`).
3. **`edde746/maven/upload`** uploads all versioned artifact files **first** with `If-None-Match: *` and
   `Cache-Control: public, max-age=31536000, immutable` (R2 rejects overwrites atomically with HTTP 412), and then
   uploads only new or modified `maven-metadata.xml` files (guarded with `If-Match` / `If-None-Match`) and their
   sibling checksums with `Cache-Control: no-cache`.

Each publisher repository's `release` environment needs these secrets:

- `R2_ENDPOINT`: Cloudflare R2 S3 API endpoint (`https://<account-id>.r2.cloudflarestorage.com`)
- `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`: bucket-scoped (`maven`, Object Read & Write) R2 API token credentials
- `SIGNING_KEY` and `SIGNING_KEY_PASSWORD`: ASCII-armoured GPG signing key
