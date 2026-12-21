plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val externalJniLibsProp = (findProperty("externalJniLibsDir") as String?)
    ?.trim()
    ?.takeIf { it.isNotEmpty() }
val resolvedJniLibsDir = externalJniLibsProp?.let { file(it) }
    ?: rootProject.file("../../.runtime/android/jniLibs")

val ksPath = (findProperty("tavernKeystoreFile") as String?)?.trim()?.takeIf { it.isNotEmpty() }
val ksStoreCred = (findProperty("tavernKeystorePass") as String?)?.trim().orEmpty()
val ksAlias = (findProperty("tavernKeyAlias") as String?)?.trim().orEmpty()
val ksKeyCred = (findProperty("tavernKeyPass") as String?)?.trim().orEmpty()

val requestedAbis = (findProperty("tavernAbiFilters") as String?)
    ?.split(",")
    ?.map { it.trim() }
    ?.filter { it.isNotEmpty() }
    .orEmpty()

android {
    namespace = "com.tavern.remote"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.tavern.remote"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "1.0.0"

        if (requestedAbis.isNotEmpty()) {
            ndk {
                abiFilters += requestedAbis
            }
        }
    }

    signingConfigs {
        if (ksPath != null && file(ksPath).isFile && ksAlias.isNotEmpty() && ksStoreCred.isNotEmpty()) {
            create("release") {
                storeFile = file(ksPath)
                storePassword = ksStoreCred
                keyAlias = ksAlias
                keyPassword = if (ksKeyCred.isNotEmpty()) ksKeyCred else ksStoreCred
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            signingConfigs.findByName("release")?.let { signingConfig = it }
        }
        debug {
            isMinifyEnabled = false
        }
    }

    sourceSets {
        getByName("main") {
            if (resolvedJniLibsDir.exists()) {
                jniLibs.srcDirs(resolvedJniLibsDir)
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
    }

    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.0")
    implementation("com.google.android.material:material:1.12.0")

    implementation("androidx.camera:camera-core:1.3.4")
    implementation("androidx.camera:camera-camera2:1.3.4")
    implementation("androidx.camera:camera-lifecycle:1.3.4")
    implementation("androidx.camera:camera-view:1.3.4")
    implementation("com.google.zxing:core:3.5.3")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
