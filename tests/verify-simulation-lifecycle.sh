#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_OS:-}" == Linux ]]
[[ -z "$(docker ps -aq)" && -z "$(docker volume ls -q)" ]]
root="$(cd "$(dirname "$0")/.." && pwd)"
state="${SIMULATION_STATE_DIR:?missing state directory}"
receipt="$state/installation.json"
wrapper="$root/scripts/simulation-release.sh"
private="$(mktemp -d)"
trap 'rm -rf -- "$private"' EXIT
printf '%s\n' "${SIMULATION_ACCEPTANCE_AGE_KEY:?missing acceptance identity}" > "$private/identity"
unset SIMULATION_ACCEPTANCE_AGE_KEY

"$wrapper" install "${INSTALL_RUN_ID:?missing install run}" "$private/identity"
cp "$receipt" "$private/first.json"
generation="$(jq -er .generation "$receipt")"
docker volume ls --filter "label=otc.mac.demo.generation=$generation" --format '{{.Name}}' | sort > "$private/volumes"
test -s "$private/volumes"
docker create --name t554-unrelated-perimeter --network none "$(jq -er '.runningImages | to_entries[] |
  select(.key | endswith("-api-docs-1")) | .value' "$receipt")"

"$wrapper" update "${UPDATE_RUN_ID:?missing update run}" "$private/identity" api-docs
python3 - "$private/first.json" "$receipt" <<'PY'
import json
from pathlib import Path
import sys
before, after = [json.loads(Path(path).read_text()) for path in sys.argv[1:]]
assert after["generation"] == before["generation"]
assert after["tenants"] == before["tenants"]
assert len(after["tenants"]) == 10
assert set(after["componentUpdates"]) == {"api-docs"}
assert set(after["runningImages"]) == set(before["runningImages"])
changes = [name for name, image in after["runningImages"].items() if image != before["runningImages"][name]]
assert changes == ["/" + before["generation"] + "-api-docs-1"], changes
PY
cp "$receipt" "$private/updated.json"
"$wrapper" uninstall
"$wrapper" uninstall
test -z "$(docker ps -q)"
test -n "$(docker ps -aq --filter name=t554-unrelated-perimeter)"
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$generation" --filter label=com.docker.compose.service=api-docs)"
docker volume ls --filter "label=otc.mac.demo.generation=$generation" --format '{{.Name}}' | sort | diff - "$private/volumes"
if ! "$wrapper" install "$INSTALL_RUN_ID" "$private/identity"; then
  docker ps -a --filter "label=com.docker.compose.project=$generation" --format '{{.Names}} {{.Status}}'
  docker ps -a --filter "name=$generation-" --format '{{.Names}} {{.Status}}'
  exit 1
fi
cmp "$receipt" "$private/updated.json"
"$wrapper" resume
printf '%s\n' 'API docs updated independently. Ten funded tenants were restored with the original volumes and image IDs.' >> "$GITHUB_STEP_SUMMARY"
