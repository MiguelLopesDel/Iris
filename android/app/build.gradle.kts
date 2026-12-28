plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
    id("org.jetbrains.kotlin.plugin.serialization")
}

val configuredIrisServerUrl = providers.gradleProperty("irisServerUrl")
    .orElse(providers.environmentVariable("IRIS_SERVER_URL"))
    .orNull
    .orEmpty()

// The app carries the server's version (pyproject.toml), so a release of both
// is one number. versionCode orders releases: 0.7.0 -> 700, 1.2.3 -> 10203.
private val versionLine = rootProject.file("../pyproject.toml").readLines()
    .firstNotNullOf { Regex("""^version = "((\d+)\.(\d+)\.(\d+)[^"]*)"$""").find(it) }
    .groupValues
val irisVersion: String = versionLine[1]
val irisVersionCode: Int = versionLine[2].toInt() * 10000 + versionLine[3].toInt() * 100 + versionLine[4].toInt()

// The release key never enters the repository: its file and passwords come from
// Gradle properties or the environment. Without them the release APK is unsigned.
fun releaseSetting(name: String): String? =
    providers.gradleProperty(name).orElse(providers.environmentVariable(name)).orNull?.takeIf { it.isNotBlank() }
val releaseKeystore = releaseSetting("IRIS_RELEASE_KEYSTORE")

fun escapeBuildConfigString(value: String): String = value
    .replace("\\", "\\\\")
    .replace("\"", "\\\"")

android {
    namespace = "com.iris.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.iris.app"
        minSdk = 26
        targetSdk = 35
        versionCode = irisVersionCode
        versionName = irisVersion


        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        vectorDrawables {
            useSupportLibrary = true
        }
    }

    testBuildType = "lab"

    signingConfigs {
        if (releaseKeystore != null) {
            create("release") {
                storeFile = file(releaseKeystore)
                storePassword = releaseSetting("IRIS_RELEASE_KEYSTORE_PASSWORD")
                keyAlias = releaseSetting("IRIS_RELEASE_KEY_ALIAS") ?: "iris"
                keyPassword = releaseSetting("IRIS_RELEASE_KEY_PASSWORD") ?: storePassword
            }
        }
    }

    buildTypes {
        getByName("debug") {
            val defaultUrl = configuredIrisServerUrl.ifBlank { "http://10.0.2.2:8000/" }
            buildConfigField(
                "String",
                "IRIS_DEFAULT_SERVER_URL",
                "\"${escapeBuildConfigString(defaultUrl)}\""
            )
        }
        create("lab") {
            initWith(getByName("debug"))
            applicationIdSuffix = ".lab"
            matchingFallbacks += listOf("debug")
            isDebuggable = true
        }
        release {
            if (releaseKeystore != null) signingConfig = signingConfigs.getByName("release")
            buildConfigField(
                "String",
                "IRIS_DEFAULT_SERVER_URL",
                "\"${escapeBuildConfigString(configuredIrisServerUrl)}\""
            )
            // Phones only: the text reader's libraries for emulators nearly doubled the download.
            ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a") }
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_21
        targetCompatibility = JavaVersion.VERSION_21
    }

    kotlinOptions {
        jvmTarget = "21"
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    testOptions {
        unitTests {
            isIncludeAndroidResources = true
            all {
                it.systemProperty("iris.uiReportDir", System.getProperty("iris.uiReportDir") ?: "")
                it.systemProperty("iris.uiMatrixFull", System.getProperty("iris.uiMatrixFull") ?: "")
            }
        }
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    androidTestImplementation(composeBom)

    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.7")
    implementation("androidx.activity:activity-compose:1.9.3")

    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")

    // Navigation
    implementation("androidx.navigation:navigation-compose:2.8.5")

    // Coil for Image Loading & Video Thumbnails
    implementation("io.coil-kt:coil-compose:2.7.0")
    implementation("io.coil-kt:coil-video:2.7.0")

    // Media3 ExoPlayer for Video Playback
    implementation("androidx.media3:media3-exoplayer:1.5.1")
    implementation("androidx.media3:media3-ui:1.5.1")

    // Networking (Retrofit + OkHttp + Serialization)
    implementation("com.squareup.retrofit2:retrofit:2.11.0")
    implementation("com.squareup.retrofit2:converter-kotlinx-serialization:2.11.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // QR scanning for pairing; works without Google Play services.
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")

    // On-device text recognition (Latin script), bundled: works offline and without Play Services.
    implementation("com.google.mlkit:text-recognition:16.0.1")
    implementation("com.squareup.okhttp3:logging-interceptor:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")

    // DataStore Preferences
    implementation("androidx.datastore:datastore-preferences:1.1.1")

    // Coroutines
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")

    // Security & Keystore-backed storage
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    // WorkManager for durable background uploads and sync
    implementation("androidx.work:work-runtime-ktx:2.10.0")

    // Debugging / Preview
    debugImplementation("androidx.compose.ui:ui-tooling")
    debugImplementation("androidx.compose.ui:ui-test-manifest")

    // Testing
    testImplementation(composeBom)
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.9.0")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    testImplementation("com.squareup.okhttp3:okhttp-tls:4.12.0")
    testImplementation("androidx.compose.ui:ui-test-junit4")
    testImplementation("org.robolectric:robolectric:4.14.1")

    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test.espresso:espresso-core:3.6.1")
    androidTestImplementation("androidx.compose.ui:ui-test-junit4")
    androidTestImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    androidTestImplementation("androidx.work:work-testing:2.10.0")
}
