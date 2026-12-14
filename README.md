# maven

The Maven repository of edde746's Kotlin libraries (`dev.edde746:*` and their Gradle plugins), served by GitHub Pages
at **https://edde746.github.io/maven/**.

| Source | What it publishes here |
|---|---|
| [kmp-kit](https://github.com/edde746/kmp-kit) | `desktop-platform`, `trackers`, `compose-focus`, the `dev.edde746.strings` plugin |
| [mpv-build](https://github.com/edde746/mpv-build) | `mpv-engine-core`, `mpv-engine-desktop`, `mpv-engine-android`, `mpv-android`, the `dev.edde746.mpv-artifacts` plugin |

Each source's release workflow publishes a tagged version here as one commit (`dev.edde746 kmp-kit <version>`,
`dev.edde746 mpv-build kotlin <version>`, `dev.edde746 mpv-build gradle-plugin <version>`) and never replaces a
published file; nothing is published by hand. Every file is signed (`.asc`) by the key `35D926AB946847B2`. Releases
publish no javadoc jars (only Maven Central asks for them); the first versions here, copied from Maven Central, have
them.

## Using it

In `settings.gradle.kts`, so `dev.edde746` artifacts come only from here:

```kotlin
pluginManagement {
    repositories {
        exclusiveContent {
            forRepository { maven("https://edde746.github.io/maven/") }
            // The plugins' markers are in dev.edde746.<plugin>, their implementations in dev.edde746.
            filter { includeGroupByRegex("""dev\.edde746(\..+)?""") }
        }
        gradlePluginPortal()
    }
}

dependencyResolutionManagement {
    repositories {
        exclusiveContent {
            forRepository { maven("https://edde746.github.io/maven/") }
            filter { includeGroup("dev.edde746") }
        }
        mavenCentral()
    }
}
```

## Size

GitHub Pages publishes at most 1 GB, and no file may be over 100 MB. An mpv-build release is about 70 MB (its
`mpv-android` AAR, the Android natives, is 54 MB), a kmp-kit release a few MB. To make room, delete the versions no
released app pins: the version's directory, and its `<version>` line in the artifact's `maven-metadata.xml` (then
rewrite the `.md5`, `.sha1`, `.sha256` and `.sha512` beside it). Git keeps every file a commit ever held, so that frees
Pages but not the repository: when the repository nears 1 GB, the owner replaces its history with one commit of the
current tree.
