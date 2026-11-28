#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ "${1:-}" == --help ]]; then
    printf '%s\n' 'Usage: bash OpenTradingCore-install.run [PRIVATE_STATE_DIRECTORY]' \
        'Default state directory: /var/lib/opentradingcore/simulation (root) or ~/.opentradingcore/simulation'
    exit 0
fi
if [[ $# -gt 1 ]]; then
    printf '%s\n' 'Supply at most one persistent state directory.' >&2
    exit 2
fi

digest='@SIMULATION_MANIFEST_SHA256@'
if [[ ! "$digest" =~ ^[a-f0-9]{64}$ ]]; then
    printf '%s\n' 'This template needs an accepted release archive.' >&2
    exit 2
fi

if [[ "$(uname -s)" != Linux || ! -r /etc/os-release ]]; then
    printf '%s\n' 'Use this single-file installer on a Linux server.' >&2
    exit 1
fi
source /etc/os-release
if [[ "${ID:-}" != ubuntu || "${VERSION_ID:-}" != 24.04 ]]; then
    printf '%s\n' 'This single-file installer currently targets Ubuntu 24.04.' >&2
    exit 1
fi

packages=()
for dependency in python3 git openssl skopeo flock; do
    if ! command -v "$dependency" >/dev/null; then
        case "$dependency" in
            flock) packages+=(util-linux) ;;
            *) packages+=("$dependency") ;;
        esac
    fi
done
if (( ${#packages[@]} )); then
    apt=(apt-get)
    if (( EUID != 0 )); then apt=(sudo apt-get); fi
    "${apt[@]}" -o Acquire::Retries=3 update
    "${apt[@]}" -o Acquire::Retries=3 install -y --no-install-recommends "${packages[@]}"
fi

default_state="$HOME/.opentradingcore/simulation"
if (( EUID == 0 )); then default_state=/var/lib/opentradingcore/simulation; fi
state="${1:-$default_state}"
release_store="$state.releases"
mkdir -p "$release_store"
if [[ -L "$release_store" || ! -O "$release_store" ]] || [[ "$(stat -c '%a' "$release_store")" != 700 ]]; then
    printf '%s\n' 'Use a private release directory owned by the account running the installer.' >&2
    exit 1
fi
release_store="$(cd "$release_store" && pwd -P)"
release="$release_store/$digest"
exec 9>"$release_store/.unpack.lock"
flock 9
if [[ ! -e "$release" ]]; then
    temporary="$(mktemp -d "$release_store/.unpack-XXXXXXXX")"
    trap 'rm -rf -- "$temporary"' EXIT
    archive_start="$(awk '/^__OPENTRADINGCORE_RELEASE_ARCHIVE__$/ {print NR+1; exit}' "$0")"
    [[ "$archive_start" =~ ^[1-9][0-9]*$ ]]
    # Database and web images read tracked files under their own container UIDs.
    tail -n +"$archive_start" "$0" | tar --no-same-owner -xpf - -C "$temporary"
    (cd "$temporary/simulation-release" && printf '%s  simulation-images.json\n' "$digest" | sha256sum -c -)
    mv -- "$temporary/simulation-release" "$release"
    rmdir -- "$temporary"
    trap - EXIT
fi
(cd "$release" && printf '%s  simulation-images.json\n' "$digest" | sha256sum -c -)
flock -u 9
exec 9>&-
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    if (( EUID == 0 )); then
        bash "$release/deployment/prepare-host.sh"
    else
        sudo bash "$release/deployment/prepare-host.sh"
    fi
fi
if ! docker info >/dev/null 2>&1; then
    if (( EUID == 0 )) && [[ "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" == '' ]] && command -v systemctl >/dev/null; then
        systemctl start docker
    fi
    docker info >/dev/null
fi
docker compose version >/dev/null

exec "$release/install.sh" "$digest" "$state"
