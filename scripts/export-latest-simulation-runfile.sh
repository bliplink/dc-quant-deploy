#!/usr/bin/env bash
# Use the owner's identity to prepare one independently installable server file.
set -euo pipefail
umask 077
identity="${1:?usage: export-latest-simulation-runfile.sh OWNER_IDENTITY [OUTPUT_FILE]}"
output="${2:-OpenTradingCore-install.run}"
[[ $# -le 2 && -f "$identity" && ! -e "$output" && ! -L "$output" ]]
repo=bliplink/dc-quant-deploy
branch=release/public-simulation-20261126
root="$(cd "$(dirname "$0")" && pwd)"
staging="$(mktemp -d)"
temporary=''
cleanup() {
    rm -rf -- "$staging"
    if [[ -n "$temporary" ]]; then rm -f -- "$temporary"; fi
}
trap cleanup EXIT

gh run list --repo "$repo" --workflow public-simulation-candidate.yml --branch "$branch" \
    --event push --status success --limit 25 --json databaseId,headSha \
    --jq '.[] | [.databaseId, .headSha] | @tsv' > "$staging/runs"
selected=false
while IFS=$'\t' read -r run revision; do
    [[ "$run" =~ ^[0-9]+$ && "$revision" =~ ^[0-9a-f]{40}$ ]]
    if [[ "$(gh api "repos/$repo/actions/runs/$run/artifacts" --jq \
        ".artifacts | any(.name == \"accepted-installer-$revision\" and .expired == false)")" == true ]]; then
        selected=true
        break
    fi
done < "$staging/runs"
if [[ "$selected" != true ]]; then
    printf '%s\n' 'No unexpired installer release passed both architecture checks.' >&2
    exit 1
fi

gh run download "$run" --repo "$repo" --name "accepted-installer-$revision" --dir "$staging/package"
(cd "$staging/package" && shasum -a 256 -c SHA256SUMS)
digest="$(shasum -a 256 "$staging/package/simulation-images.json" | cut -d' ' -f1)"
temporary="$(mktemp "$(dirname "$output")/.installer-XXXXXXXX")"
if [[ -f "$staging/package/OpenTradingCore-install.run.age" ]]; then
    age -d -i "$identity" "$staging/package/OpenTradingCore-install.run.age" > "$temporary"
else
    age -d -i "$identity" "$staging/package/simulation-release.tar.age" |
        bash "$root/build-simulation-runfile.sh" "$digest" > "$temporary"
fi
bash "$temporary" --help
chmod 0700 "$temporary"
ln -- "$temporary" "$output"
printf 'GitHub Actions run %s, release %s\n' "$run" "$revision"
shasum -a 256 "$output"
