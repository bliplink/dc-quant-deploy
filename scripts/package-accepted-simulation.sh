#!/usr/bin/env bash
# Export the tested OCI files for delivery without distributing the owner's decryption identity.
set -euo pipefail
umask 077
run_id="${1:?expected a successful acceptance run ID}"
identity="${2:?expected the owner identity file}"
destination="${3:?expected a new private release directory}"
shift 3
[[ "$run_id" =~ ^[0-9]+$ && -f "$identity" && ! -e "$destination" ]]
root="${SIMULATION_RELEASE_CHECKOUT:-$(cd "$(dirname "$0")/.." && pwd)}"
repository=bliplink/dc-quant-deploy
revision="$(git -C "$root" rev-parse HEAD)"
verified="$(gh run view "$run_id" --repo "$repository" --json conclusion,headSha,headBranch,workflowName,jobs --jq '
  select(.conclusion=="success" and .headBranch=="release/public-simulation-20261126" and
         .workflowName=="Public simulation candidate images" and
         any(.jobs[]; .name=="Clean Linux installation" and .conclusion=="success") and
         any(.jobs[]; .name=="Clean Linux ARM64 installation" and .conclusion=="success")) | .headSha')"
[[ "$revision" == "$verified" ]] || { echo "Use the exact checkout for the accepted Linux run" >&2; exit 1; }
mkdir -p "$(dirname "$destination")"
mkdir -m 700 "$destination"
work="$(mktemp -d "$destination/.export-XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
gh run download "$run_id" --repo "$repository" --name "accepted-linux-amd64-images-$revision" --dir "$work/accepted"
gh run download "$run_id" --repo "$repository" --name "accepted-linux-arm64-images-$revision" --dir "$work/accepted-arm"
cmp "$work/accepted/simulation-images.json" "$work/accepted-arm/simulation-images.json"
for service in "$@"; do
  case "$service" in
    public-web|trade-web|tenant-web|platform-web|api-docs|order|trade|market-data|gateway|robot|admin-bootstrap|login|manager|liquidation|price-feed|projection) ;;
    *) printf 'Unknown component: %s\n' "$service" >&2; exit 2 ;;
  esac
done
wants_component() {
  local candidate="$1" requested
  shift
  [[ $# == 0 ]] && return 0
  for requested in "$@"; do
    [[ "$requested" == "$candidate" ]] && return 0
  done
  return 1
}
for group in public-web trade-web tenant-web platform-web api-docs trading-core robot admin-bootstrap login manager liquidation price-feed projection; do
  components=("$group")
  if [[ "$group" == trading-core ]]; then components=(order trade market-data gateway); fi
  downloaded=false
  for service in "${components[@]}"; do
    wants_component "$service" "$@" || continue
    if ! "$downloaded"; then
      gh run download "$run_id" --repo "$repository" --name "candidate-$group-$revision" --dir "$work/artifact"
      downloaded=true
    fi
    pin="$(git -C "$root" rev-parse "HEAD:sources/$service")"
    name="$service-$pin.oci.tar"
    age --decrypt --identity "$identity" --output "$work/$name" "$work/artifact/$name.age"
    expected="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["images"][sys.argv[2]])' \
        "$work/accepted/simulation-images.json" "$service")"
    actual="$(shasum -a 256 "$work/$name" | cut -d' ' -f1)"
    [[ "$actual" == "$expected" ]]
    python3 "$root/scripts/verify-simulation-oci.py" "$work/$name" "$pin"
    mv "$work/$name" "$destination/"
  done
  if "$downloaded"; then rm -r "$work/artifact"; fi
done
# Carry the pinned installer and its Git tree (including source revision links).
# A new server needs neither repository credentials nor a mutable branch checkout.
bash "$root/scripts/stage-simulation-installer.sh" "$destination"
# This manifest is the completion marker. A partial export has no installable manifest.
mv "$work/accepted/simulation-images.json" "$destination/"
shasum -a 256 "$destination/simulation-images.json"
