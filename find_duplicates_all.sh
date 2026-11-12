#!/usr/bin/env bash

set -euo pipefail

usage() {
    printf 'Usage: %s <albums_directory> <output_directory>\n' "${0##*/}" >&2
    exit 2
}

[[ $# -eq 2 ]] || usage

albums_dir=$(cd -- "$1" && pwd)
mkdir -p -- "$2"
output_dir=$(cd -- "$2" && pwd)

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
duplicate_script="$script_dir/find_duplicates.sh"

if [[ ! -f "$duplicate_script" ]]; then
    printf 'Error: cannot find %s\n' "$duplicate_script" >&2
    printf 'Keep run_all_albums.sh next to find_duplicates.sh.\n' >&2
    exit 1
fi

processed=0

# Albums are immediate subdirectories. Photos from * directories are source
# folders, not albums, and must not be processed as albums.
while IFS= read -r -d '' album; do
    album_name=${album##*/}
    album_output_dir="$output_dir/$album_name"
    mkdir -p -- "$album_output_dir"

    matches_file="$album_output_dir/matches.txt"
    mismatches_file="$album_output_dir/mismatches.txt"
    stats_file="$album_output_dir/stats.txt"

    # Keep stdout and stderr separate, and continue with the next album
    # even if processing this one fails.
    if bash "$duplicate_script" "$album" >"$matches_file" 2>"$mismatches_file"; then
        exit_code=0
    else
        exit_code=$?
    fi

    matches=$(wc -l < "$matches_file" | tr -d '[:space:]')
    mismatches=$(wc -l < "$mismatches_file" | tr -d '[:space:]')

    {
        printf 'album: %s\n' "$album"
        printf 'matching_files: %s\n' "$matches"
        printf 'sha256_mismatches: %s\n' "$mismatches"
        printf 'exit_code: %s\n' "$exit_code"
    } > "$stats_file"

    printf 'Processed: %s (matches: %s, SHA-256 mismatches: %s, exit: %s)\n' \
        "$album_name" "$matches" "$mismatches" "$exit_code"

    processed=$((processed + 1))
done < <(
    find "$albums_dir" -mindepth 1 -maxdepth 1 -type d \
        ! -name 'Photos from *' \
        ! -path "$output_dir" \
        -print0
)

if [[ $processed -eq 0 ]]; then
    printf 'No album directories found in: %s\n' "$albums_dir"
fi

