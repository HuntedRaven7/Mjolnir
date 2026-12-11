#!/usr/bin/env bash
# Prepare apt on a GitHub-hosted runner. The ubuntu-26.04 image carries a
# Microsoft apt source whose 26.04 index returns 403, which aborts apt update
# before any Mjolnir tool can be installed. Runner sources are disposable.
set -euo pipefail

sudo find /etc/apt/sources.list.d -maxdepth 1 -type f \
    \( -iname '*microsoft*' -o -iname '*ms-repo*' \) -delete 2>/dev/null || true
sudo apt-get update -qq
