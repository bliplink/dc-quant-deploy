#!/usr/bin/env bash
# Emit an executable header followed by the staged simulation-release tar stream.
set -euo pipefail
digest="${1:?expected SHA256 of simulation-images.json}"
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]
root="$(cd "$(dirname "$0")" && pwd)"
sed "s/@SIMULATION_MANIFEST_SHA256@/$digest/" "$root/run-simulation-installer.sh"
printf '%s\n' '__OPENTRADINGCORE_RELEASE_ARCHIVE__'
cat
