#!/bin/sh
"exec" "`dirname $0`/.venv/bin/python" "$0" "$@"
"""Download images from Yandex Disk and restore their first-upload timestamp."""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import requests

API_BASE = "https://cloud-api.yandex.net/v1/disk"
PAGE_SIZE = 1000

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".png", ".tif", ".tiff", ".gif",
    ".webp", ".avif", ".heic", ".heif", ".bmp", ".dng", ".cr2",
    ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".rw2",
    ".orf", ".raf", ".pef", ".ptx", ".3fr", ".fff", ".iiq",
}

QUICKTIME_VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".qt",
}

XMP_VIDEO_EXTENSIONS = {
    ".avi", ".asf", ".wmv", ".flv", ".swf",
}

OTHER_VIDEO_EXTENSIONS = {
    ".mkv", ".webm", ".mts", ".m2ts", ".mpg", ".mpeg",
    ".m2v", ".ogv", ".vob", ".ts",
}


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def normalize_remote_path(value: str) -> str:
    value = value.strip()

    if value in ("", "/", "disk:", "disk:/"):
        return "disk:/"

    if value.startswith("disk:"):
        suffix = value[len("disk:"):].lstrip("/")
    else:
        suffix = value.lstrip("/")

    return "disk:/" + suffix.rstrip("/")


def parse_api_datetime(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)

    return parsed


def format_exif_offset(value: dt.datetime) -> str:
    offset = value.utcoffset()

    if offset is None:
        return "+00:00"

    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)

    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def api_get_json(
    session: requests.Session,
    endpoint: str,
    **params: Any,
) -> dict[str, Any]:

    url = f"{API_BASE}{endpoint}"

    for attempt in range(5):
        try:
            response = session.get(
                url,
                params=params,
                timeout=(20, 60),
            )

            if response.status_code == 429 or response.status_code >= 500:
                if attempt == 4:
                    response.raise_for_status()

                retry_after = response.headers.get("Retry-After")

                delay = (
                    float(retry_after)
                    if retry_after
                    else min(2 ** attempt, 30)
                )

                log(
                    f"API returned HTTP {response.status_code}; "
                    f"retrying in {delay:g}s"
                )

                time.sleep(delay)
                continue

            response.raise_for_status()
            return response.json()

        except requests.RequestException:
            if attempt == 4:
                raise

            time.sleep(min(2 ** attempt, 30))

    raise RuntimeError("API request failed unexpectedly")


def list_directory(
    session: requests.Session,
    remote_dir: str,
) -> Iterator[dict[str, Any]]:

    offset = 0

    while True:
        data = api_get_json(
            session,
            "/resources",
            path=remote_dir,
            limit=PAGE_SIZE,
            offset=offset,
        )

        embedded = data.get("_embedded") or {}
        items = embedded.get("items") or []

        if not items:
            return

        yield from items

        offset += len(items)
        total = embedded.get("total")

        if total is not None and offset >= total:
            return

        if total is None and len(items) < PAGE_SIZE:
            return


def walk_files(
    session: requests.Session,
    remote_root: str,
) -> Iterator[dict[str, Any]]:
    """Recursively yield every file, regardless of its media type."""

    pending = [remote_root]

    while pending:
        current_dir = pending.pop()

        for item in list_directory(session, current_dir):
            item_type = item.get("type")
            item_path = item.get("path")

            if not item_path:
                log(
                    f"WARN: API item has no path: "
                    f"{item.get('name', '<unknown>')}"
                )
                continue

            if item_type == "dir":
                pending.append(item_path)

            elif item_type == "file":
                yield item


def local_path_for_remote(
    remote_file: str,
    remote_root: str,
    output_dir: Path,
) -> Path:

    full_path = PurePosixPath(
        remote_file.removeprefix("disk:")
    )

    root_path = PurePosixPath(
        remote_root.removeprefix("disk:")
    )

    relative = full_path.relative_to(root_path)

    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(
            f"Unsafe path returned by API: {remote_file}"
        )

    return output_dir.joinpath(*relative.parts)


def download_file(
    api_session: requests.Session,
    download_session: requests.Session,
    remote_path: str,
    target: Path,
    expected_size: int | None,
    overwrite: bool,
) -> bool:
    """Download atomically. Return True if a new download was performed."""

    if target.exists() and not overwrite:
        if (
            expected_size is not None
            and target.is_file()
            and target.stat().st_size == expected_size
        ):
            return False

        raise FileExistsError(
            f"{target} already exists but its size differs "
            "(or cannot be checked). Use --overwrite."
        )

    link_data = api_get_json(
        api_session,
        "/resources/download",
        path=remote_path,
    )

    href = link_data.get("href")

    if not href:
        raise RuntimeError(
            f"Download URL missing for {remote_path}"
        )

    target.parent.mkdir(parents=True, exist_ok=True)

    temporary = target.with_name(target.name + ".part")

    try:
        # Never send OAuth token to Yandex's temporary download URL.
        with download_session.get(
            href,
            stream=True,
            timeout=(30, 180),
        ) as response:

            response.raise_for_status()

            with temporary.open("wb") as output:
                for chunk in response.iter_content(
                    chunk_size=1024 * 1024
                ):
                    if chunk:
                        output.write(chunk)

        if (
            expected_size is not None
            and temporary.stat().st_size != expected_size
        ):
            raise IOError(
                f"Downloaded size mismatch for {remote_path}: "
                f"expected {expected_size}, "
                f"got {temporary.stat().st_size}"
            )

        os.replace(temporary, target)
        return True

    finally:
        temporary.unlink(missing_ok=True)


def classify_file(
    item: dict[str, Any],
    path: Path,
) -> str:

    extension = path.suffix.lower()

    media_type = str(
        item.get("media_type") or ""
    ).lower()

    mime_type = str(
        item.get("mime_type") or ""
    ).lower()

    if (
        media_type == "image"
        or mime_type.startswith("image/")
        or extension in IMAGE_EXTENSIONS
    ):
        return "image"

    if extension in QUICKTIME_VIDEO_EXTENSIONS:
        return "quicktime_video"

    if extension in XMP_VIDEO_EXTENSIONS:
        return "xmp_video"

    if extension in OTHER_VIDEO_EXTENSIONS:
        return "other_video"

    if media_type == "video" or mime_type.startswith("video/"):
        return "other_video"

    return "other"


def run_exiftool(
    exiftool: str,
    file_path: Path,
    *arguments: str,
) -> None:

    command = [
        exiftool,
        "-overwrite_original",
        "-P",
        *arguments,
        str(file_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        details = (
            result.stderr or result.stdout
        ).strip()

        raise RuntimeError(
            details or
            f"ExifTool exited with status {result.returncode}"
        )


def read_date_metadata(
    exiftool: str,
    file_path: Path,
) -> dict[str, Any]:
    """Read relevant dates from all metadata groups."""

    command = [
        exiftool,
        "-json",
        "-G1",
        "-a",
        "-s",
        "-CreateDate",
        "-TrackCreateDate",
        "-MediaCreateDate",
        "-DateTimeOriginal",
        "-OffsetTimeOriginal",
        "-SubSecTimeOriginal",
        "-CreationDate",
        str(file_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        details = (
            result.stderr or result.stdout
        ).strip()

        raise RuntimeError(
            details or
            f"ExifTool exited with status {result.returncode}"
        )

    data = json.loads(result.stdout)

    return data[0] if data else {}


def get_tag(
    metadata: dict[str, Any],
    tag_name: str,
    preferred_groups: tuple[str, ...] = (),
) -> tuple[str | None, str | None]:
    """Find a tag by its final name, preferring specified groups."""

    matches = [
        (key, value)
        for key, value in metadata.items()
        if key.split(":")[-1].split(" (")[0] == tag_name
        and value not in (None, "", {})
    ]

    for group in preferred_groups:
        for key, value in matches:
            if key.startswith(group + ":"):
                return str(value), key

    if matches:
        return str(matches[0][1]), matches[0][0]

    return None, None


def valid_date_value(value: str | None) -> bool:

    if not value:
        return False

    return (
        not value.startswith("0000:00:00")
        and value not in {
            "0000:00:00 00:00:00",
            "0000:00:00",
        }
    )


def write_image_create_date(
    exiftool: str,
    file_path: Path,
    uploaded_at: dt.datetime,
) -> str:
    """Preserve EXIF CreateDate, otherwise use DateTimeOriginal or Yandex."""

    metadata = read_date_metadata(exiftool, file_path)

    existing, _ = get_tag(
        metadata,
        "CreateDate",
        ("EXIF",),
    )

    if valid_date_value(existing):
        return "existing EXIF:CreateDate"

    original, _ = get_tag(
        metadata,
        "DateTimeOriginal",
        ("EXIF",),
    )

    offset, _ = get_tag(
        metadata,
        "OffsetTimeOriginal",
        ("EXIF",),
    )

    subseconds, _ = get_tag(
        metadata,
        "SubSecTimeOriginal",
        ("EXIF",),
    )

    if valid_date_value(original):
        arguments = [
            f"-EXIF:CreateDate={original}"
        ]

        if offset:
            arguments.append(
                f"-EXIF:OffsetTimeDigitized={offset}"
            )

        if subseconds:
            arguments.append(
                f"-EXIF:SubSecTimeDigitized={subseconds}"
            )

        source = "EXIF:DateTimeOriginal"

    else:
        arguments = [
            (
                "-EXIF:CreateDate="
                f"{uploaded_at.strftime('%Y:%m:%d %H:%M:%S')}"
            ),
            (
                "-EXIF:OffsetTimeDigitized="
                f"{format_exif_offset(uploaded_at)}"
            ),
        ]

        source = "Yandex created"

    run_exiftool(
        exiftool,
        file_path,
        *arguments,
    )

    return source


_EXIF_DATETIME_RE = re.compile(
    r"^(?P<date>\d{4}:\d{2}:\d{2} "
    r"\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d+))?"
    r"(?P<zone>Z|[+-]\d{2}:?\d{2})?$"
)


def parse_exif_datetime(
    value: str,
    offset_value: str | None = None,
) -> tuple[dt.datetime, str | None]:

    match = _EXIF_DATETIME_RE.match(value.strip())

    if not match:
        raise ValueError(
            f"Unsupported DateTimeOriginal value: {value!r}"
        )

    parsed = dt.datetime.strptime(
        match.group("date"),
        "%Y:%m:%d %H:%M:%S",
    )

    zone = match.group("zone") or offset_value

    if zone:
        if zone == "Z":
            tz = dt.timezone.utc
            normalized_offset = "+00:00"

        else:
            compact = zone.replace(":", "")

            sign = 1 if compact[0] == "+" else -1
            hours = int(compact[1:3])
            minutes = int(compact[3:5])

            tz = dt.timezone(
                sign * dt.timedelta(
                    hours=hours,
                    minutes=minutes,
                )
            )

            normalized_offset = (
                f"{compact[:3]}:{compact[3:5]}"
            )

        parsed = parsed.replace(tzinfo=tz)

    else:
        normalized_offset = None

    fraction = match.group("fraction")

    if fraction:
        parsed = parsed.replace(
            microsecond=int((fraction + "000000")[:6])
        )

    return parsed, normalized_offset


def format_datetime_for_quicktime(
    value: dt.datetime,
) -> str:
    """QuickTime integer date tags are stored in UTC."""

    if value.tzinfo is not None:
        value = value.astimezone(
            dt.timezone.utc
        ).replace(tzinfo=None)

    return value.strftime("%Y:%m:%d %H:%M:%S")


def format_datetime_with_offset(
    value: dt.datetime,
) -> str:

    base = value.strftime("%Y:%m:%d %H:%M:%S")

    if value.tzinfo is None:
        return base

    return base + format_exif_offset(value)


def write_quicktime_video_create_date(
    exiftool: str,
    file_path: Path,
    uploaded_at: dt.datetime,
) -> str:
    """Write QuickTime creation dates without overwriting existing dates."""

    metadata = read_date_metadata(exiftool, file_path)

    # Preserve any existing movie, track, media, or Apple creation date.
    for tag_name, groups in (
        ("CreateDate", ("QuickTime", "XMP", "EXIF")),
        ("TrackCreateDate", ("QuickTime",)),
        ("MediaCreateDate", ("QuickTime",)),
        ("CreationDate", ("Keys", "QuickTime", "UserData")),
    ):
        existing, _ = get_tag(
            metadata,
            tag_name,
            groups,
        )

        if valid_date_value(existing):
            return f"existing {tag_name}"

    original, _ = get_tag(
        metadata,
        "DateTimeOriginal",
        ("EXIF", "UserData", "QuickTime", "XMP"),
    )

    offset, _ = get_tag(
        metadata,
        "OffsetTimeOriginal",
        ("EXIF", "XMP"),
    )

    if valid_date_value(original):
        source_date, source_offset = parse_exif_datetime(
            original,
            offset,
        )
        source = "DateTimeOriginal"

    else:
        source_date = uploaded_at
        source_offset = format_exif_offset(uploaded_at)
        source = "Yandex created"

    quicktime_date = format_datetime_for_quicktime(
        source_date
    )

    arguments = [
        f"-QuickTime:CreateDate={quicktime_date}",
        f"-QuickTime:TrackCreateDate={quicktime_date}",
        f"-QuickTime:MediaCreateDate={quicktime_date}",
    ]

    # String-based dates require an explicit timezone.
    if source_offset:
        local_with_offset = format_datetime_with_offset(
            source_date
        )

        arguments.append(
            f"-Keys:CreationDate={local_with_offset}"
        )

        arguments.append(
            f"-XMP-xmp:CreateDate={local_with_offset}"
        )

    run_exiftool(
        exiftool,
        file_path,
        *arguments,
    )

    return source


def write_xmp_video_create_date(
    exiftool: str,
    file_path: Path,
    uploaded_at: dt.datetime,
) -> str:
    """Write XMP CreateDate for other supported video containers."""

    metadata = read_date_metadata(exiftool, file_path)

    for tag_name in ("CreateDate", "CreationDate"):
        existing, _ = get_tag(
            metadata,
            tag_name,
            ("XMP", "QuickTime", "EXIF", "RIFF", "Keys"),
        )

        if valid_date_value(existing):
            return f"existing {tag_name}"

    original, _ = get_tag(
        metadata,
        "DateTimeOriginal",
        ("EXIF", "RIFF", "XMP", "QuickTime"),
    )

    offset, _ = get_tag(
        metadata,
        "OffsetTimeOriginal",
        ("EXIF", "XMP"),
    )

    if valid_date_value(original):
        source_date, _ = parse_exif_datetime(
            original,
            offset,
        )
        source = "DateTimeOriginal"

    else:
        source_date = uploaded_at
        source = "Yandex created"

    run_exiftool(
        exiftool,
        file_path,
        (
            "-XMP-xmp:CreateDate="
            f"{format_datetime_with_offset(source_date)}"
        ),
    )

    return source


def set_file_modify_date(
    file_path: Path,
    created: dt.datetime,
) -> None:

    stat = file_path.stat()

    os.utime(
        file_path,
        (stat.st_atime, created.timestamp()),
    )


def main() -> int:

    parser = argparse.ArgumentParser(
        description=(
            "Download every file from Yandex Disk. "
            "Set filesystem modification time to Yandex `created`."
        )
    )

    parser.add_argument(
        "output",
        type=Path,
        help="Local destination directory",
    )

    parser.add_argument(
        "--remote-path",
        default="disk:/",
        help='Yandex Disk folder (default: "disk:/")',
    )

    parser.add_argument(
        "--token",
        default=os.environ.get("YANDEX_DISK_TOKEN"),
        help="OAuth token; preferably use YANDEX_DISK_TOKEN",
    )

    parser.add_argument(
        "--exiftool",
        default="exiftool",
        help="ExifTool executable",
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download and replace existing files",
    )

    args = parser.parse_args()

    if not args.token:
        parser.error(
            "Set YANDEX_DISK_TOKEN or pass --token"
        )

    exiftool = shutil.which(args.exiftool)

    if not exiftool:
        parser.error(
            f"ExifTool executable not found: {args.exiftool}"
        )

    remote_root = normalize_remote_path(
        args.remote_path
    )

    output_dir = args.output.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    api_session = requests.Session()

    api_session.headers.update(
        {
            "Authorization": f"OAuth {args.token}",
            "Accept": "application/json",
        }
    )

    download_session = requests.Session()

    downloaded = reused = failed = missing_created = 0

    image_dates_written = image_dates_kept = 0
    video_dates_written = video_dates_kept = 0

    metadata_skipped = mtime_set = 0

    try:
        for item in walk_files(
            api_session,
            remote_root,
        ):
            remote_path = item["path"]
            name = item.get("name", remote_path)

            try:
                target = local_path_for_remote(
                    remote_path,
                    remote_root,
                    output_dir,
                )

                was_downloaded = download_file(
                    api_session,
                    download_session,
                    remote_path,
                    target,
                    item.get("size"),
                    args.overwrite,
                )

                downloaded += int(was_downloaded)
                reused += int(not was_downloaded)

                created_raw = item.get("created")

                if not created_raw:
                    missing_created += 1
                    metadata_skipped += 1

                    log(
                        f"DOWNLOADED, no Yandex created timestamp: "
                        f"{target}"
                    )
                    continue

                created = parse_api_datetime(
                    created_raw
                )

                file_type = classify_file(
                    item,
                    target,
                )

                try:
                    if file_type == "image":
                        source = write_image_create_date(
                            exiftool,
                            target,
                            created,
                        )

                        if source.startswith("existing"):
                            image_dates_kept += 1
                        else:
                            image_dates_written += 1

                    elif file_type == "quicktime_video":
                        source = write_quicktime_video_create_date(
                            exiftool,
                            target,
                            created,
                        )

                        if source.startswith("existing"):
                            video_dates_kept += 1
                        else:
                            video_dates_written += 1

                    elif file_type == "xmp_video":
                        source = write_xmp_video_create_date(
                            exiftool,
                            target,
                            created,
                        )

                        if source.startswith("existing"):
                            video_dates_kept += 1
                        else:
                            video_dates_written += 1

                    else:
                        source = "not applicable"

                        if file_type == "other_video":
                            metadata_skipped += 1

                except Exception as exc:
                    failed += 1
                    source = f"metadata ERROR: {exc}"

                # Apply Yandex first-upload time to every file.
                set_file_modify_date(
                    target,
                    created,
                )

                mtime_set += 1

                log(
                    f"OK: {target} "
                    f"type={file_type}; "
                    f"CreateDate={source}; "
                    f"FileModifyDate={created.isoformat()}"
                )

            except Exception as exc:
                failed += 1

                log(
                    f"ERROR: {name} ({remote_path}): {exc}"
                )

    finally:
        api_session.close()
        download_session.close()

    log(
        "\nDone: "
        f"downloaded={downloaded}, "
        f"reused={reused}, "
        f"failed={failed}, "
        f"FileModifyDate_set={mtime_set}, "
        f"missing_created={missing_created}, "
        f"image_CreateDate_written={image_dates_written}, "
        f"image_CreateDate_kept={image_dates_kept}, "
        f"video_CreateDate_written={video_dates_written}, "
        f"video_CreateDate_kept={video_dates_kept}, "
        f"metadata_skipped={metadata_skipped}"
    )

    return 1 if failed or missing_created else 0


if __name__ == "__main__":
    raise SystemExit(main())

