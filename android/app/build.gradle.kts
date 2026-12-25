plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "io.github.alexott1977.fs2ffbridge"
    compileSdk = 34

    defaultConfig {
        applicationId = "io.github.alexott1977.fs2ffbridge"
        minSdk = 26   // adaptives Symbol ohne PNG-Dateien, und Vordergrunddienste wie hier gebraucht
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        release {
            // Keine Verschleierung: die App ist klein und soll nachvollziehbar bleiben.
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

// Bewusst ohne AndroidX und ohne weitere Bibliotheken: alles Noetige steckt im Android-Framework.
// Das haelt die APK klein und den Bau unabhaengig von Versionskonflikten.
dependencies {
}
