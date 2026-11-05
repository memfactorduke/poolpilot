#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
destination=${1:-"$project/build/proxy"}
mkdir -p "$destination"
destination=$(CDPATH= cd -- "$destination" && pwd)
base=e6e5708e677adb2463d45accdd24bc9fd028ddd8
archive="$destination/upstream.tgz"
curl -fsSL "https://codeload.github.com/router-for-me/CLIProxyAPI/tar.gz/$base" -o "$archive"
expected=45d766358b7e6c453031800af6f1ba6fa1a30bf06a9aca9de8e39141aeaf5b56
actual=$(shasum -a 256 "$archive" | cut -d ' ' -f 1)
[ "$actual" = "$expected" ] || { echo 'Upstream checksum mismatch' >&2; exit 1; }
source_dir=$(mktemp -d "$destination/source.XXXXXX")
tar -xzf "$archive" -C "$source_dir" --strip-components=1
patch -p1 -d "$source_dir" < "$project/lossless-request-log.patch"
patch -p1 -d "$source_dir" < "$project/claude-catalog.patch"
patch -p1 -d "$source_dir" < "$project/oauth-outcomes.patch"
cd "$source_dir"
go build -trimpath -ldflags '-s -w -X main.Version=8.0.55-poolpilot' -o "$destination/cliproxyapi" ./cmd/server
printf 'Built %s\n' "$destination/cliproxyapi"
