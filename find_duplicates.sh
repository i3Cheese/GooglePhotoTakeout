#!/usr/bin/env bash

set -euo pipefail

usage() {
    printf 'Usage: %s <album_directory> <output_directory>\n' "${0##*/}" >&2
    exit 2
}

[[ $# -eq 2 ]] || usage

if [[ ! -d "$1" ]]; then
    printf 'Error: album directory does not exist: %s\n' "$1" >&2
    exit 2
fi

album=$(cd -- "$1" && pwd)
root=$(dirname -- "$album")
mkdir -p -- "$2"
output_dir=$(cd -- "$2" && pwd)

matches_file="$output_dir/matches.txt"
mismatches_file="$output_dir/mismatches.txt"
not_matched_file="$output_dir/not_matched.txt"
stats_file="$output_dir/stats.txt"
matches_tmp="$output_dir/.matches.tmp.$$"

: > "$matches_tmp"
: > "$mismatches_file"
: > "$not_matched_file"

# Collect only the Photos from * directories directly inside the Takeout root.
photo_dirs=()
while IFS= read -r -d '' photo_dir; do
    photo_dirs+=("$photo_dir")
done < <(
    find "$root" -mindepth 1 -maxdepth 1 -type d -name 'Photos from *' -print0
)

album_files_scanned=0
not_matched_album_files=0
sha256_mismatches=0
processing_errors=0

# Iterate over album files. For each one, search the Photos from * trees by
# filename, then use SHA-256 to verify any same-name candidates.
while IFS= read -r -d '' album_file; do
    ((album_files_scanned += 1))
    filename=${album_file##*/}
    relative_album_file=${album_file#"$root"/}
    has_counterpart=false
    album_hash_ready=false
    album_hash=

    if ((${#photo_dirs[@]} > 0)); then
        while IFS= read -r -d '' photo; do
            has_counterpart=true

            if [[ "$album_hash_ready" == false ]]; then
                if album_hash_output=$(shasum -a 256 "$album_file"); then
                    album_hash=${album_hash_output%% *}
                    album_hash_ready=true
                else
                    printf 'Could not calculate SHA-256: %s\n' "$relative_album_file" >&2
                    ((processing_errors += 1))
                    break
                fi
            fi

            relative_photo=${photo#"$root"/}

            if photo_hash_output=$(shasum -a 256 "$photo"); then
                photo_hash=${photo_hash_output%% *}
            else
                printf 'Could not calculate SHA-256: %s\n' "$relative_photo" >&2
                ((processing_errors += 1))
                continue
            fi

            if [[ "$album_hash" == "$photo_hash" ]]; then
                printf '%s\n' "$relative_photo" >> "$matches_tmp"
            else
                printf 'SHA-256 mismatch: %s <-> %s\n' \
                    "$relative_album_file" "$relative_photo" >> "$mismatches_file"
                ((sha256_mismatches += 1))
            fi
        done < <(find "${photo_dirs[@]}" -type f -name "$filename" -print0)
    fi

    if [[ "$has_counterpart" == false ]]; then
        printf '%s\n' "$relative_album_file" >> "$not_matched_file"
        ((not_matched_album_files += 1))
    fi
done < <(find "$album" -type f -print0)

# A source photo can match multiple same-named files inside an album. Keep
# matches.txt as a list of unique Photos from * paths.
LC_ALL=C sort -u "$matches_tmp" > "$matches_file"
rm -f -- "$matches_tmp"

matched_photo_files=$(wc -l < "$matches_file" | tr -d '[:space:]')

if (( processing_errors > 0 )); then
    exit_code=1
else
    exit_code=0
fi

{
    relative_album=${album#"$root"/}
    printf 'album: %s\n' "$relative_album"
    printf 'album_files_scanned: %s\n' "$album_files_scanned"
    printf 'matched_photo_files: %s\n' "$matched_photo_files"
    printf 'not_matched_album_files: %s\n' "$not_matched_album_files"
    printf 'sha256_mismatches: %s\n' "$sha256_mismatches"
    printf 'processing_errors: %s\n' "$processing_errors"
    printf 'exit_code: %s\n' "$exit_code"
} > "$stats_file"

exit "$exit_code"

