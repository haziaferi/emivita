pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        // SPEC:R184 Robolectric's Android images (100 to 200 MB each) come only from Google's mirror of Maven Central:
        // on GitHub's runners Maven Central answered them with HTTP 429, to Gradle as well as to Robolectric.
        // app/build.gradle.kts pins each jar's SHA-256, so the mirror cannot hand over anything else.
        exclusiveContent {
            forRepository { maven("https://maven-central.storage-download.googleapis.com/maven2/") { name = "MavenCentralMirror" } }
            filter { includeModule("org.robolectric", "android-all-instrumented") }
        }
        google()
        mavenCentral()
    }
}

rootProject.name = "Emivita"
include(":app")
