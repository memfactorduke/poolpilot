#!/bin/sh
set -eu
# The hub Mini runs macOS 26; without this, cgo stamps the build machine's version and dyld refuses to load it there.
export MACOSX_DEPLOYMENT_TARGET=${MACOSX_DEPLOYMENT_TARGET:-26.0}
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
destination=${1:-"$project/build/proxy"}
mkdir -p "$destination"
destination=$(CDPATH= cd -- "$destination" && pwd)
base=8bba7a77c6bcbfd993516d26606bfecaa4ff49d0
archive="$destination/upstream.tgz"
curl -fsSL "https://codeload.github.com/router-for-me/CLIProxyAPI/tar.gz/$base" -o "$archive"
expected=813caa36cbd4d0ec30fc9bc08bcf81d3756e86e51b76b252f1241c9a02309fa0
actual=$(shasum -a 256 "$archive" | cut -d ' ' -f 1)
[ "$actual" = "$expected" ] || { echo 'Upstream checksum mismatch' >&2; exit 1; }
source_dir=$(mktemp -d "$destination/source.XXXXXX")
tar -xzf "$archive" -C "$source_dir" --strip-components=1
patch -p1 -d "$source_dir" < "$project/lossless-request-log.patch"
patch -p1 -d "$source_dir" < "$project/claude-catalog.patch"
patch -p1 -d "$source_dir" < "$project/oauth-outcomes.patch"
patch -p1 -d "$source_dir" < "$project/reserve-affinity.patch"
patch -p1 -d "$source_dir" < "$project/dead-connections.patch"
patch -p1 -d "$source_dir" < "$project/proxy/deny-claude-subscription-inference.patch"
patch -p1 -d "$source_dir" < "$project/proxy/deny-codex-oauth-inference.patch"
patch -p1 -d "$source_dir" < "$project/proxy/allow-claude-cli-inference.patch"
patch -p1 -d "$source_dir" < "$project/proxy/fix-claude-helper-and-policy-cooldown.patch"
patch -p1 -d "$source_dir" < "$project/proxy/native-tier-scheduler.patch"
patch -p1 -d "$source_dir" < "$project/proxy/memory-efficiency.patch"
patch -p1 -d "$source_dir" < "$project/proxy/stand-in-accounts.patch"
patch -p1 -d "$source_dir" < "$project/proxy/trace-files.patch"
cd "$source_dir"
go build -trimpath -ldflags '-s -w -X main.Version=8.0.67-poolpilot -X github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth.poolPilotClaudeOAuthPolicy=cli-only -X github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth.poolPilotCodexOAuthPolicy=deny' -o "$destination/cliproxyapi" ./cmd/server
printf 'Built %s\n' "$destination/cliproxyapi"
