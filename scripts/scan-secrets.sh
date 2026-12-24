#!/bin/bash
# Look for keys, tokens and passwords in the files of this copy, committed or
# not, and in every commit up to the current one (docs/maintaining.md,
# section 3). The values it finds aren't shown. A finding that isn't a secret
# goes in .gitleaks.toml, with the reason.
#
# It uses gitleaks, in a container of its own without a network.
set -eu
cd "$(dirname "$0")/.."

# Version 8.30.1, for x86-64 and arm64.
image=ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f

[ "$(git rev-parse --is-shallow-repository)" = false ] || {
    echo "this clone doesn't have the whole history: git fetch --unshallow" >&2
    exit 2
}

files=$(mktemp -d)
trap 'rm -rf "$files"' EXIT
# Not the ignored files, such as .venv and journals, nor those deleted here.
git ls-files -z --cached --others --exclude-standard |
    while IFS= read -r -d '' file; do [ ! -f "$file" ] || printf '%s\0' "$file"; done |
    tar --create --null --files-from=- | tar --extract --directory="$files"

history=$(git rev-parse --path-format=absolute --git-common-dir) # not in this directory, in a git worktree
scan() {
    podman run --rm --network=none --volume "$PWD/.gitleaks.toml:/gitleaks.toml:ro" "$@" \
        --config=/gitleaks.toml --redact=100 --verbose --no-banner --no-color
}

status=0
echo "the files:"
scan --volume "$files:/files:ro,Z" --workdir /files "$image" dir . || status=1
echo "the history:"
scan --volume "$history:$history:ro" --volume "$PWD:$PWD:ro" --workdir "$PWD" "$image" git --log-opts=HEAD . || status=1
exit "$status"
