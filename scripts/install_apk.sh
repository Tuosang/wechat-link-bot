#!/usr/bin/env bash
# Build the companion APK and install it on the connected Android device.
#
# Prerequisites (one-time setup, all via brew):
#   brew install gradle openjdk@17
#   brew install --cask android-commandlinetools
#   sdkmanager --install "platforms;android-34" "build-tools;34.0.0" "platform-tools"
#   sdkmanager --licenses    # answer "y" to all
#   brew install --cask android-platform-tools  # for adb (if not already present)
#
# Phone must be connected via USB and authorized for ADB.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APK_DIR="${PROJECT_ROOT}/apk"

# --- Environment setup ------------------------------------------------------
# AGP 8.5.x + Gradle 8.7 want JDK 17. The brew default openjdk (currently 25)
# is too new — Gradle 8.7 won't run on it. Force JDK 17 if available.
if [[ -d /opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home ]]; then
  export JAVA_HOME=/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home
elif [[ -d /opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home ]]; then
  export JAVA_HOME=/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home
  echo "WARN: openjdk@17 not found; falling back to default openjdk at $JAVA_HOME" >&2
  echo "      AGP 8.5 may not support JDK >= 22; install JDK 17: brew install openjdk@17" >&2
fi
export PATH="${JAVA_HOME:-}/bin:${PATH}"

# Android SDK from brew cask android-commandlinetools.
if [[ -d /opt/homebrew/share/android-commandlinetools ]]; then
  export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
  export ANDROID_SDK_ROOT="$ANDROID_HOME"
fi

if ! command -v gradle >/dev/null 2>&1; then
  echo "ERROR: 'gradle' not in PATH. Install: brew install gradle" >&2
  exit 1
fi
if [[ -z "${ANDROID_HOME:-}" ]]; then
  echo "ERROR: ANDROID_HOME unset. Install: brew install --cask android-commandlinetools" >&2
  exit 1
fi

cd "${APK_DIR}"

# --- Generate wrapper if missing -------------------------------------------
if [[ ! -f gradle/wrapper/gradle-wrapper.jar ]]; then
  echo "gradle-wrapper.jar missing; generating..."
  gradle wrapper --gradle-version 8.7
fi

# --- Build ------------------------------------------------------------------
./gradlew :app:assembleDebug

APK_PATH="${APK_DIR}/app/build/outputs/apk/debug/app-debug.apk"
if [[ ! -f "${APK_PATH}" ]]; then
  echo "ERROR: build succeeded but apk not found at ${APK_PATH}" >&2
  exit 1
fi

# --- Install ----------------------------------------------------------------
if ! adb devices | grep -q $'\tdevice$'; then
  echo "ERROR: no authorized adb device. Plug phone in, accept the USB debug prompt, retry." >&2
  exit 1
fi

adb install -r "${APK_PATH}"

cat <<EOF

Installed. Next steps on phone:
  1. Open 'wxbot bridge' app, set Mac host:port + auth_token, tap Start
  2. Settings -> Apps -> Special access -> Notification access -> enable for wxbot
  3. Verify a connected foreground notification appears
EOF
