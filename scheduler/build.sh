#!/bin/sh
set -eu
cd "$(dirname "$0")"
xcrun clang -O2 -fobjc-arc -fvisibility=hidden -Wall -Wextra -Werror \
  -dynamiclib -framework Foundation -o "${1:-poolpilot-tier.dylib}" poolpilot-tier.m
