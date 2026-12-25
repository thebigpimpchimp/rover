import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

// The signing key and its passwords are never in the public code. Without them the APK is built
// with Android's debug key instead (fine for trying it yourself).
val signingFile = file("signing.properties")
val signing = Properties().apply { if (signingFile.exists()) signingFile.inputStream().use { load(it) } }
val hasSigning = signingFile.exists() && file("spotseek.keystore").exists()
val buildNumber = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
// the public download (built with -PpublicBuild=true) has bit-perfect greyed out until it works
val publicBuild = (project.findProperty("publicBuild") as String?) == "true"

android {
    namespace = "app.spotseek"
    compileSdk = 35

    defaultConfig {
        applicationId = "app.spotseek"
        minSdk = 26
        targetSdk = 35
        versionCode = buildNumber
        versionName = (project.findProperty("versionName") as String?) ?: "1.0.$buildNumber"   // A.1 (yours) or 1.0 (public)
        buildConfigField("boolean", "PUBLIC_BUILD", publicBuild.toString())
        ndk { abiFilters += listOf("arm64-v8a") }
    }

    buildFeatures { buildConfig = true }

    signingConfigs {
        if (hasSigning) create("release") {
            storeFile = file("spotseek.keystore")
            storePassword = signing.getProperty("storePassword")
            keyAlias = signing.getProperty("keyAlias")
            keyPassword = signing.getProperty("keyPassword")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (hasSigning) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
        }
        debug {
            if (hasSigning) signingConfig = signingConfigs.getByName("release")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        System.getenv("CHAQUOPY_BUILD_PYTHON")?.let { buildPython(it) }
        pip {
            // pydantic-core (Rust) is built for Android by the workflow and dropped in /wheels
            options("--find-links", rootProject.file("wheels").absolutePath)
            install("pydantic==2.14.4")
            install("aioslsk==1.7.3")
            install("mutagen")
            install("certifi")
        }
        // spotseek reads its web page and icons from disk, so unpack it
        extractPackages("spotseek_app")
        pyc { src = false }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-ktx:1.10.1")
    // Android Auto browsing with an on-screen search box (MediaBrowserServiceCompat.onSearch)
    implementation("androidx.media:media:1.7.0")
}
