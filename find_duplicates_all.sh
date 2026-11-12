#!/usr/bin/env bash

set -euo pipefail

usage() {
    printf 'Usage: %s <albums_directory> <output_directory>\n' "${0##*/}" >&2
    exit 2
}

[[ $# -eq 2 ]] || usage

if [[ ! -d "$1" ]]; then
    printf 'Error: albums directory does not exist: %s\n' "$1" >&2
    exit 2
fi

albums_dir=$(cd -- "$1" && pwd)
mkdir -p -- "$2"
output_dir=$(cd -- "$2" && pwd)

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
duplicate_script="$script_dir/find_duplicates.sh"

if [[ ! -f "$duplicate_script" ]]; then
    printf 'Error: cannot find %s\n' "$duplicate_script" >&2
    printf 'Keep find_duplicates_all.sh next to find_duplicates.sh.\n' >&2
    exit 1
fi

processed=0
failed=0

# Album directories are immediate children; Photos from * directories are
# source folders and must not be treated as albums.
while IFS= read -r -d '' album; do
    album_name=${album##*/}
    album_output_dir="$output_dir/$album_name"

    if bash "$duplicate_script" "$album" "$album_output_dir"; then
        printf 'Processed: %s\n' "$album_name"
        [[ ! -f "$album_output_dir/stats.txt" ]] || cat "$album_output_dir/stats.txt"
    else
        exit_code=$?
        printf 'Failed: %s (exit code: %s)\n' "$album_name" "$exit_code" >&2
        ((failed += 1))
    fi

    ((processed += 1))
done < <(
    find "$albums_dir" -mindepth 1 -maxdepth 1 -type d \
        ! -name 'Photos from *' \
        ! -path "$output_dir" \
        -print0
)

if (( processed == 0 )); then
    printf 'No album directories found in: %s\n' "$albums_dir"
fi

printf 'Finished: %s album(s) processed, %s failed.\n' "$processed" "$failed"

(( failed == 0 ))

