#!/bin/bash
set -euo pipefail
export GIT_TERMINAL_PROMPT=0
base=4334a025cfdfcbf10ed5d98d5f07914797e7c19f
patch="$GITHUB_WORKSPACE/AyuGram-iOS.patch"
tree="$RUNNER_TEMP/AyuGram-iOS"

case "$1" in
  diagnostics)
    uname -m
    xcode-select -p
    xcodebuild -version
    xcrun --sdk iphoneos --show-sdk-version
    xcrun simctl list runtimes
    swift --version
    python3 --version
    df -h "$RUNNER_TEMP"
    shasum -a 256 -c ci/patch.sha256
    test "$(uname -m)" = arm64
    xcodebuild -version | grep -Fx 'Xcode 27.1'
    python3 -c 'import sys; sys.exit(sys.version_info < (3,10))'
    ;;
  swift-tests)
    package=$(mktemp -d "$RUNNER_TEMP/ayu-tests.XXXXXX")
    cd "$package"
    git apply --whitespace=error --include='submodules/AyuGram/*' "$patch"
    cd submodules/AyuGram
    test -f BUILD && test -d Sources && test -d Tests
    cat > Package.swift <<'SWIFT'
// swift-tools-version: 5.9
import PackageDescription
let package = Package(
    name: "AyuGram",
    platforms: [.macOS(.v13)],
    targets: [
        .target(name: "AyuGram", path: "Sources"),
        .testTarget(name: "AyuGramTests", dependencies: ["AyuGram"], path: "Tests")
    ]
)
SWIFT
    swift test --jobs 2
    ;;
  prepare)
    git init --quiet "$tree"
    cd "$tree"
    git remote add origin https://github.com/TelegramMessenger/Telegram-iOS.git
    git fetch --no-tags --depth 1 origin "$base"
    git checkout --quiet --detach FETCH_HEAD
    test "$(git rev-parse HEAD)" = "$base"
    git apply --check --index --whitespace=error "$patch"
    git submodule update --init --recursive --jobs 4 --depth 1
    git apply --whitespace=error "$patch"
    python3 -B "$GITHUB_WORKSPACE/Tools/ios.py" --repo . doctor
    df -h "$RUNNER_TEMP"
    # Operational floor for this template, not a measured size of the full build.
    python3 -c 'import shutil,sys; sys.exit("Less than 12 GiB free after checkout") if shutil.disk_usage(".").free < 12*1024**3 else None'
    ;;
  *) exit 64 ;;
esac
