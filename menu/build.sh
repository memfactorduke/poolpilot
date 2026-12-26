#!/bin/sh
set -eu

bundle=${1:?Pass the destination .app path}
url=${2:-https://openclaws-mac-mini.tailc90c8f.ts.net:8319}
case "$url" in
    https://*[!A-Za-z0-9./:_-]*) exit 2 ;;
    https://*) ;;
    *) exit 2 ;;
esac
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python=${POOLPILOT_PYTHON:-$(command -v python3)}
"$python" -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11 or newer is required"'
runtime="$source_dir/.build-runtime"
# PyObjC is compiled for one Python version, so packages kept from an older python3 can't load in the new app.
version='import sys; print("%d.%d" % sys.version_info[:2])'
if [ "$("$runtime/bin/python" -c "$version" 2>/dev/null)" != "$("$python" -c "$version")" ]; then
    "$python" -m venv --clear "$runtime"
fi
"$runtime/bin/python" -m pip install --quiet 'pyobjc-framework-Cocoa==13.0'
python_home=$("$python" -c 'import sys; print(sys.base_prefix)')
python_library="$python_home/Python"
site_packages=$("$runtime/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources/menu/vendor"
cp "$source_dir/poolpilot.py" "$source_dir/signin.py" "$bundle/Contents/Resources/menu/"
cp "$source_dir/vendor/"*.py "$source_dir/vendor/LICENSE" "$source_dir/vendor/NOTICE" "$bundle/Contents/Resources/menu/vendor/"
ditto "$site_packages" "$bundle/Contents/Resources/python"
"$python" - "$bundle/Contents/Resources" <<'PY'
from pathlib import Path
import shutil
import sys
for cache in Path(sys.argv[1]).rglob('__pycache__'):
    shutil.rmtree(cache)
PY
swiftc -parse-as-library -swift-version 6 -O -o "$bundle/Contents/MacOS/PoolPilot" "$source_dir/PoolPilot.swift"
cat > "$bundle/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>PoolPilot</string>
<key>CFBundleIdentifier</key><string>com.memfactor.poolpilot</string>
<key>CFBundleName</key><string>PoolPilot</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.4</string>
<key>CFBundleURLTypes</key><array><dict><key>CFBundleURLName</key><string>PoolPilot account sign-in</string><key>CFBundleURLSchemes</key><array><string>poolpilot</string></array></dict></array>
<key>LSUIElement</key><true/>
<key>PoolPilotURL</key><string>$url</string>
<key>PoolPilotPythonHome</key><string>$python_home</string>
<key>PoolPilotPythonLibrary</key><string>$python_library</string>
</dict></plist>
PLIST
plutil -lint "$bundle/Contents/Info.plist"
codesign --force --sign - "$bundle"
codesign --verify --deep --strict "$bundle"
