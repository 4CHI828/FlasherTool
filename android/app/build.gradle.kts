plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// 版本號：發布時由 GitHub Actions 傳入（-PappVersionName=0.1.0 -PappVersionCode=1）
val appVersionName = (project.findProperty("appVersionName") as String?) ?: "0.1.0"
val appVersionCode = ((project.findProperty("appVersionCode") as String?) ?: "1").toInt()

android {
    namespace = "com.chi828.flasher"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.chi828.flasher"
        minSdk = 29
        targetSdk = 35
        versionCode = appVersionCode
        versionName = appVersionName
    }

    // 簽章：GitHub Actions 從 secrets 還原 keystore；沒有的話（例如自己編譯）改用 debug 簽章
    val ksFile = file(System.getenv("ANDROID_KEYSTORE_FILE") ?: "release.jks")
    signingConfigs {
        if (ksFile.exists()) {
            create("release") {
                storeFile = ksFile
                storePassword = System.getenv("ANDROID_KEYSTORE_PASS")
                keyAlias = System.getenv("ANDROID_KEY_ALIAS") ?: "flasher"
                keyPassword = System.getenv("ANDROID_KEYSTORE_PASS")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (ksFile.exists()) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }
    packaging {
        resources.excludes += setOf("META-INF/versions/9/OSGI-INF/MANIFEST.MF", "META-INF/DEPENDENCIES", "META-INF/LICENSE*", "META-INF/NOTICE*")
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    // ADB 通訊協定（Wi-Fi 連線與 Android 11+ 無線偵錯配對）：內嵌 libadb-android 3.1.1 並修正卡住的問題，見 libadb/README.md
    implementation(project(":libadb"))
    // 產生 ADB 用的 X.509 憑證
    implementation("com.github.MuntashirAkon:sun-security-android:1.1")
    // 配對需要 TLS 1.3：使用自帶的 Conscrypt，不依賴系統隱藏 API
    implementation("org.conscrypt:conscrypt-android:2.5.3")
    // 從 payload.bin 提取鏡像：xz／bzip2／zstd 解壓縮
    implementation("org.tukaani:xz:1.10")
    implementation("org.apache.commons:commons-compress:1.27.1")
    implementation("com.github.luben:zstd-jni:1.5.6-8@aar")
    // 無線偵錯 QR Code 配對：產生 QR Code
    implementation("com.google.zxing:core:3.5.3")
    // 增量 OTA 的 BROTLI_BSDIFF
    implementation("org.brotli:dec:0.1.2")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
