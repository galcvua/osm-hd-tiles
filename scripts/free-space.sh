#!/usr/bin/env bash
set -euo pipefail
echo "Disk space before cleanup"
df -h /
sudo rm -rf -- /usr/local/lib/android/sdk /usr/local/.ghcup /usr/share/dotnet /usr/share/swift
echo "Disk space after cleanup"
df -h /
