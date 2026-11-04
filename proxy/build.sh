#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
destination=${1:-"$project/build/proxy"}
mkdir -p "$destination"
destination=$(CDPATH= cd -- "$destination" && pwd)
base=01b24f1f95dc9b309765212c52b25b25e005ff01
archive="$destination/upstream.tgz"
curl -fsSL "https://codeload.github.com/router-for-me/CLIProxyAPI/tar.gz/$base" -o "$archive"
expected=c8207bc6b05c9097ad2b2cb93dc220412256da6c6a758bbb40de7a7bbce60c29
actual=$(shasum -a 256 "$archive" | cut -d ' ' -f 1)
[ "$actual" = "$expected" ] || { echo 'Upstream checksum mismatch' >&2; exit 1; }
source_dir=$(mktemp -d "$destination/source.XXXXXX")
tar -xzf "$archive" -C "$source_dir" --strip-components=1
patch -p1 -d "$source_dir" < "$project/lossless-request-log.patch"
patch -p1 -d "$source_dir" < "$project/claude-catalog.patch"
patch -p1 -d "$source_dir" < "$project/oauth-outcomes.patch"
cd "$source_dir"
go build -trimpath -ldflags '-s -w -X main.Version=8.0.53-poolpilot' -o "$destination/cliproxyapi" ./cmd/server
printf 'Built %s\n' "$destination/cliproxyapi"
