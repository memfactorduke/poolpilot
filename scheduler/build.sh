#!/bin/sh
set -eu
# The hub Mini runs macOS 26; match the proxy's deployment target.
export MACOSX_DEPLOYMENT_TARGET=${MACOSX_DEPLOYMENT_TARGET:-26.0}
cd "$(dirname "$0")"
xcrun clang -O2 -fobjc-arc -fvisibility=hidden -Wall -Wextra -Werror \
  -dynamiclib -framework Foundation -o "${1:-poolpilot-tier.dylib}" poolpilot-tier.m
