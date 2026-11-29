#!/usr/bin/env bash
# Install or update from independent, accepted GitHub Actions images.
set -euo pipefail
umask 077

usage() {
  cat <<'USAGE'
Usage:
  simulation-release.sh install RUN_ID OWNER_IDENTITY
  simulation-release.sh update RUN_ID OWNER_IDENTITY COMPONENT [COMPONENT...]
  simulation-release.sh uninstall
  simulation-release.sh resume

Set SIMULATION_STATE_DIR to use a custom private directory.
Use latest in place of RUN_ID to select the most recent successful release run.
Updates select api-docs, platform-web, public-web, tenant-web or trade-web.
USAGE
}
operation="${1:-}"
case "$operation" in
  --help|-h) usage; exit 0 ;;
  install|update|uninstall|resume) shift ;;
  *) usage >&2; exit 2 ;;
esac
root="$(cd "$(dirname "$0")/.." && pwd)"
default_state="$HOME/.opentradingcore/simulation"
if (( EUID == 0 )); then default_state=/var/lib/opentradingcore/simulation; fi
state="${SIMULATION_STATE_DIR:-$default_state}"
if [[ "$(uname -s)" != Linux ]]; then
  printf '%s\n' 'This installer uses a local Linux Docker engine. See the separate Colima documentation for macOS.' >&2
  exit 1
fi
if [[ "$operation" == uninstall || "$operation" == resume ]]; then
  [[ $# == 0 ]] || { usage >&2; exit 2; }
  exec python3 "$root/scripts/simulation-lifecycle.py" "$operation" --state-dir "$state"
fi
if [[ "$operation" == install && -f "$state/installation.json" ]]; then
  exec python3 "$root/scripts/simulation-lifecycle.py" resume --state-dir "$state"
fi
run="${1:?expected an accepted GitHub Actions run ID}"
identity="${2:?expected the release owner identity file}"
shift 2
[[ ( "$run" == latest || "$run" =~ ^[0-9]+$ ) && -f "$identity" ]]
if [[ "$operation" == install && $# != 0 || "$operation" == update && $# == 0 ]]; then usage >&2; exit 2; fi
for component in "$@"; do
  case "$component" in
    api-docs|platform-web|public-web|tenant-web|trade-web) ;;
    *) printf 'Unsupported in-place component: %s\n' "$component" >&2; exit 2 ;;
  esac
done

packages=()
for tool in age gh git openssl python3 skopeo flock; do
  if ! command -v "$tool" >/dev/null; then
    case "$tool" in
      flock) packages+=(util-linux) ;;
      *) packages+=("$tool") ;;
    esac
  fi
done
privileged=()
if (( EUID != 0 )); then privileged=(sudo); fi
if (( ${#packages[@]} )); then
  "${privileged[@]}" apt-get -o Acquire::Retries=3 update
  "${privileged[@]}" apt-get -o Acquire::Retries=3 install -y --no-install-recommends "${packages[@]}"
fi
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  "${privileged[@]}" bash "$root/prepare-host.sh"
fi
docker info >/dev/null
gh auth status --hostname github.com >/dev/null 2>&1 || {
  printf '%s\n' 'Configure GitHub read access to the release workflow before installing.' >&2
  exit 1
}

store="$state.releases"
mkdir -p "$store"
[[ ! -L "$store" && -O "$store" && "$(stat -c '%a' "$store")" == 700 ]]
store="$(cd "$store" && pwd -P)"
exec 9>"$store/.download.lock"
flock 9
work="$(mktemp -d "$store/.download-XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT

repo=bliplink/dc-quant-deploy
if [[ "$run" == latest ]]; then
  run="$(gh run list --repo "$repo" --workflow public-simulation-candidate.yml \
    --branch release/public-simulation-20261126 --event push --status success --limit 1 \
    --json databaseId --jq '.[0].databaseId')"
  [[ "$run" =~ ^[0-9]+$ ]] || { printf '%s\n' 'No accepted release run was found.' >&2; exit 1; }
fi
revision="$(gh run view "$run" --repo "$repo" --json conclusion,headSha --jq 'select(.conclusion=="success") | .headSha')"
[[ "$revision" =~ ^[a-f0-9]{40}$ ]]
release="$store/$revision"
if [[ ! -e "$release" || "$operation" == update ]]; then
  git -C "$work" init -q
  git -C "$work" fetch --quiet --depth=1 --no-tags "https://github.com/$repo.git" "$revision"
  git -C "$work" checkout --quiet --detach FETCH_HEAD
  SIMULATION_RELEASE_CHECKOUT="$work" bash "$root/scripts/package-accepted-simulation.sh" "$run" "$identity" "$work/release" "$@"
  if [[ "$operation" == install ]]; then
    mv -- "$work/release" "$release"
  else
    release="$work/release"
  fi
fi
digest="$(sha256sum "$release/simulation-images.json" | cut -d' ' -f1)"
if [[ "$operation" == install ]]; then
  bash "$release/install.sh" "$digest" "$state"
  find "$release" -maxdepth 1 -type f -name '*.oci.tar' -delete
else
  args=()
  for component in "$@"; do args+=(--component "$component"); done
  python3 "$root/scripts/simulation-lifecycle.py" update --state-dir "$state" \
    --bundle "$release" --bundle-sha256 "$digest" "${args[@]}"
fi
