#!/bin/sh

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] USERNAME OUTPUT_DIR

Download all videos from a TikTok user profile.

Arguments:
  USERNAME       TikTok username (with or without @)
  OUTPUT_DIR     Directory for downloaded videos, metadata and archive

Options:
  -h, --help     Show this help message and exit

Output structure:
  OUTPUT_DIR/
    arx.txt      Download archive
    videos/      Downloaded videos
    metadata/    JSON metadata for each video

Examples:
  $(basename "$0") foobar ./tiktok-user_bulk-DL
  $(basename "$0") @foobar ./tiktok-user_bulk-DL
EOF
}

set_creation_time() {
    video=$1
    upload_date=$2

    # TikTok upload_date is YYYYMMDD (UTC).
    case "$upload_date" in
        [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;;
        *)
            echo "Skipping creation_time: invalid upload date '$upload_date'" >&2
            return 0
            ;;
    esac

    year=${upload_date%????}
    month_day=${upload_date#????}
    month=${month_day%??}
    day=${month_day#??}

    creation_time="${year}-${month}-${day}T00:00:00Z"

    temp_video="${video%.*}.creation-time-tmp.${video##*.}"

    echo "Setting creation_time=$creation_time: $video" >&2

    if ! ffmpeg \
        -hide_banner \
        -loglevel error \
        -y \
        -i "$video" \
        -map 0 \
        -map_metadata 0 \
        -c copy \
        -metadata "creation_time=$creation_time" \
        "$temp_video"; then
        rm -f "$temp_video"
        echo "Failed to update creation_time: $video" >&2
        return 1
    fi

    # Preserve original filesystem timestamps during remuxing.
    touch -r "$video" "$temp_video" 2>/dev/null || :

    mv -f "$temp_video" "$video" || return 1

    # Set filesystem modification time to upload date.
    python3 - "$video" "$upload_date" <<'PY'
import os
import sys
from datetime import datetime, timezone

path, upload_date = sys.argv[1:3]

try:
    timestamp = datetime.strptime(
        upload_date, "%Y%m%d"
    ).replace(tzinfo=timezone.utc).timestamp()
    stat = os.stat(path)

    # Update mtime while preserving access time.
    os.utime(
        path,
        ns=(stat.st_atime_ns, int(timestamp * 1_000_000_000)),
    )
except Exception as exc:
    print(f"Failed to set filesystem modification time: {path}: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}

# Internal mode used by yt-dlp after each download.
if [ "${1-}" = "--set-creation-time" ]; then
    shift
    set_creation_time "$1" "$2"
    exit $?
fi


case "${1-}" in
    -h|--help)
        usage
        exit 0
        ;;
esac

if [ "$#" -ne 2 ]; then
    usage >&2
    exit 1
fi

username=${1#@}
output_dir=$2

if [ -z "$username" ]; then
    echo "Username cannot be empty" >&2
    exit 1
fi

for cmd in yt-dlp ffmpeg python3; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        echo "Required command not found: $cmd" >&2
        exit 1
    fi
done

mkdir -p "$output_dir/videos" "$output_dir/metadata" || exit 1

# Resolve output directory to an absolute path.
output_dir=$(CDPATH= cd "$output_dir" && pwd) || exit 1

# Resolve this script's path for the yt-dlp post-download hook.
script_dir=$(CDPATH= cd "$(dirname "$0")" && pwd) || exit 1
script_path="$script_dir/$(basename "$0")"

# Safely quote the script path for the command executed by yt-dlp.
shell_quote() {
    printf "'"
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
    printf "'"
}

exec_command="$(shell_quote "$script_path") --set-creation-time %(filepath)q %(upload_date)q"

yt-dlp \
    --yes-playlist \
    -i \
    --download-archive "$output_dir/arx.txt" \
    --playlist-reverse \
    \
    --progress \
    -P "$output_dir/videos" \
    -P "infojson:$output_dir/metadata" \
    \
    --write-info-json \
    --no-clean-info-json \
    --no-write-playlist-metafiles \
    \
    --embed-metadata \
    --no-embed-info-json \
    \
    --exec "after_move:$exec_command" \
    \
    -o "%(autonumber+0)04d-%(fulltitle)s-%(channel)s--[%(webpage_url_domain)s-%(id)s].%(ext)s" \
    --restrict-filenames \
    --trim-filenames 200 \
    \
    "https://www.tiktok.com/@$username"

