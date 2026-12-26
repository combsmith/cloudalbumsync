#!/usr/bin/env bash
# <bitbar.title>CloudAlbumSync</bitbar.title>
# <bitbar.version>0.2.0</bitbar.version>
# <bitbar.desc>Four-layer health monitor and controls for CloudAlbumSync.</bitbar.desc>
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin${PATH:+:${PATH}}"
if command -v cas >/dev/null 2>&1; then
  exec cas status --all --swiftbar
fi

printf 'CAS ?\n---\nCLI not found in PATH\n'
