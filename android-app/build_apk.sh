#!/usr/bin/env bash
# 无 Gradle 原生 Android APK 构建脚本（aapt2 + javac + d8 + zipalign + apksigner）
# 适配红米 K70（Android 14/15 HyperOS，minSdk=26 / targetSdk=34）
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="$APP_DIR/build"
SDK_DIR="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/usr/lib/android-sdk}}"

BUILD_TOOLS_DIR="$(ls -d "$SDK_DIR"/build-tools/* 2>/dev/null | sort -V | tail -n 1 || true)"
PLATFORM_JAR="$(ls "$SDK_DIR"/platforms/android-34/android.jar "$SDK_DIR"/platforms/android-*/android.jar 2>/dev/null | head -n 1 || true)"

if [ -z "$BUILD_TOOLS_DIR" ] || [ -z "$PLATFORM_JAR" ]; then
    echo "[ERROR] 未检测到 Android SDK build-tools 或 android.jar，请使用 GitHub Actions (build-android.yml) 云端编译。"
    exit 1
fi

rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/gen" "$BUILD_DIR/obj" "$BUILD_DIR/dex" "$BUILD_DIR/res_compiled"

echo "[1/6] aapt2 编译资源..."
"$BUILD_TOOLS_DIR/aapt2" compile --dir "$APP_DIR/res" -o "$BUILD_DIR/res_compiled/resources.zip"

echo "[2/6] aapt2 链接资源并生成 R.java..."
"$BUILD_TOOLS_DIR/aapt2" link \
    -o "$BUILD_DIR/app-unsigned-unaligned.apk" \
    -I "$PLATFORM_JAR" \
    --manifest "$APP_DIR/AndroidManifest.xml" \
    --java "$BUILD_DIR/gen" \
    "$BUILD_DIR/res_compiled/resources.zip"

echo "[3/6] javac 编译 Java 源码..."
find "$APP_DIR/src" "$BUILD_DIR/gen" -name "*.java" > "$BUILD_DIR/sources.txt"
javac -source 11 -target 11 -encoding UTF-8 \
    -classpath "$PLATFORM_JAR" \
    -d "$BUILD_DIR/obj" \
    @"$BUILD_DIR/sources.txt"

echo "[4/6] d8 转换为 classes.dex..."
CLASS_FILES=()
while IFS= read -r -d '' f; do
    CLASS_FILES+=("$f")
done < <(find "$BUILD_DIR/obj" -name "*.class" -print0)

"$BUILD_TOOLS_DIR/d8" --min-api 26 --lib "$PLATFORM_JAR" --output "$BUILD_DIR/dex" "${CLASS_FILES[@]}"

echo "[5/6] 打包 classes.dex 并 zipalign..."
(cd "$BUILD_DIR/dex" && zip -q -u "$BUILD_DIR/app-unsigned-unaligned.apk" classes.dex)
"$BUILD_TOOLS_DIR/zipalign" -f -p 4 \
    "$BUILD_DIR/app-unsigned-unaligned.apk" \
    "$BUILD_DIR/app-unsigned-aligned.apk"

echo "[6/6] apksigner v2+v3 签名..."
KEYSTORE="$BUILD_DIR/timesfm_ru.keystore"
if [ ! -f "$KEYSTORE" ]; then
    keytool -genkeypair -v -keystore "$KEYSTORE" \
        -storepass android -alias timesfmru -keypass android \
        -keyalg RSA -keysize 2048 -validity 10000 \
        -dname "CN=TimesFMRU,OU=Quant,O=Personal,L=Shanghai,S=SH,C=CN" >/dev/null 2>&1
fi

OUT_APK="$BUILD_DIR/TimesFM-RU-release.apk"
"$BUILD_TOOLS_DIR/apksigner" sign \
    --ks "$KEYSTORE" \
    --ks-pass pass:android \
    --key-pass pass:android \
    --ks-key-alias timesfmru \
    --out "$OUT_APK" \
    "$BUILD_DIR/app-unsigned-aligned.apk"

"$BUILD_TOOLS_DIR/apksigner" verify "$OUT_APK"
echo "构建成功: $OUT_APK ($(du -h "$OUT_APK" | cut -f1))"
