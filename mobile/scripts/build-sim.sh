#!/bin/sh
# Builds a Release (self-contained, no Metro) app for the iOS Simulator and prints its path.
#   scripts/build-sim.sh [derived-data-dir]
set -eu
cd "$(dirname "$0")/.."
DERIVED="${1:-build/DerivedData}"
npx expo prebuild -p ios --no-install >/dev/null
(cd ios && pod install >/dev/null)
xcodebuild -workspace ios/PoolPilot.xcworkspace -scheme PoolPilot -configuration Release -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' -derivedDataPath "$DERIVED" build >"$DERIVED-build.log" 2>&1 \
  || { grep -m20 -E "error:|BUILD FAILED" "$DERIVED-build.log"; exit 1; }
echo "$DERIVED/Build/Products/Release-iphonesimulator/PoolPilot.app"
