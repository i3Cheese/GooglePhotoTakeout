#!/usr/bin/env bash

set -euo pipefail

album="$1"
root="$(dirname "$album")"

# Find Photos from YYYY directories in the Takeout root.
while IFS= read -r -d '' photo_dir; do
    find "$photo_dir" -type f -print0
done < <(
    find "$root" -maxdepth 1 -type d -name 'Photos from *' -print0
) | while IFS= read -r -d '' photo; do
    filename="$(basename "$photo")"

    while IFS= read -r -d '' album_file; do
        if [[ "$(shasum -a 256 "$photo" | cut -d ' ' -f 1)" == \
              "$(shasum -a 256 "$album_file" | cut -d ' ' -f 1)" ]]; then
            printf '%s\n' "$photo"
        else
            printf 'SHA-256 mismatch: %s <-> %s\n' \
                "$album_file" "$photo" >&2
        fi
    done < <(find "$album" -type f -name "$filename" -print0)
done
