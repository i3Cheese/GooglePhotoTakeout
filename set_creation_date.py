#!/usr/bin/env python3
"""Set embedded creation-date metadata and filesystem modification time."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


QUICKTIME_TYPES = {
    "MOV", "MP4", "M4V", "3GP", "3G2", "QT",
}


def parse_datetime(value: str) -> dt.datetime:
    """Parse ISO 8601, Unix timestamps, or Google Photos date values."""
    normalized = value.strip()

    # Accept photoTakenTime itself, or a full Google Photos metadata object.
    if normalized.startswith("{"):
        try:
            data = json.loads(normalized)
            data = data.get("photoTakenTime", data)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")

            timestamp = data.get("timestamp")
            formatted = data.get("formatted")

            # Prefer the Unix timestamp: it is unambiguous.
            if timestamp is not None:
                return dt.datetime.fromtimestamp(
                    float(timestamp), tz=dt.timezone.utc
                )
            if formatted:
                normalized = str(formatted).strip()
            else:
                raise ValueError(
                    'JSON must contain "timestamp" or "formatted"'
                )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise argparse.ArgumentTypeError(
                f"Invalid Google Photos date JSON: {exc}"
            ) from exc

    # A bare number is interpreted as Unix epoch seconds.
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", normalized):
        try:
            return dt.datetime.fromtimestamp(
                float(normalized), tz=dt.timezone.utc
            )
        except (OverflowError, OSError, ValueError) as exc:
            raise argparse.ArgumentTypeError(
                f"Invalid Unix timestamp: {normalized!r}"
            ) from exc

    # Google Photos Takeout format, e.g. "17 May 2016, 16:00:22 UTC".
    try:
        return dt.datetime.strptime(
            normalized, "%d %b %Y, %H:%M:%S UTC"
        ).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        pass

    # ISO 8601. A missing timezone means UTC.
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"

    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date/time {value!r}; accepted formats include ISO 8601, "
            "Unix epoch seconds, Google Photos formatted dates, and "
            "Google Photos photoTakenTime JSON objects."
        ) from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)

    return parsed


def exif_datetime(value: dt.datetime) -> str:
    """Format the wall-clock part for EXIF date tags."""
    return value.strftime("%Y:%m:%d %H:%M:%S")


def offset_string(value: dt.datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        return "+00:00"

    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def iso_datetime(value: dt.datetime) -> str:
    return value.isoformat(timespec="seconds")


def run_exiftool(exiftool: str, *args: str) -> str:
    result = subprocess.run(
        [exiftool, *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout).strip()
            or f"ExifTool exited with status {result.returncode}"
        )
    return result.stdout


def get_file_type(exiftool: str, path: Path) -> tuple[str, str]:
    output = run_exiftool(
        exiftool, "-json", "-FileType", "-MIMEType", str(path)
    )
    metadata = json.loads(output)[0]
    return (
        str(metadata.get("FileType", "")).upper(),
        str(metadata.get("MIMEType", "")).lower(),
    )


def set_image_dates(
    exiftool: str, path: Path, value: dt.datetime
) -> None:
    date = exif_datetime(value)
    offset = offset_string(value)

    args = [
        "-EXIF:DateTimeOriginal=" + date,
        "-EXIF:CreateDate=" + date,
        "-EXIF:ModifyDate=" + date,
        "-EXIF:OffsetTimeOriginal=" + offset,
        "-EXIF:OffsetTimeDigitized=" + offset,
        "-EXIF:OffsetTime=" + offset,
        "-XMP-xmp:CreateDate=" + iso_datetime(value),
    ]
    run_exiftool(exiftool, "-overwrite_original", *args, str(path))


def set_quicktime_video_dates(
    exiftool: str, path: Path, value: dt.datetime
) -> None:
    # QuickTime integer creation-date fields are stored in UTC.
    utc_date = value.astimezone(dt.timezone.utc).strftime(
        "%Y:%m:%d %H:%M:%S"
    )

    # Keys:CreationDate is a string field; retain the supplied wall time
    # and its explicit UTC offset there.
    local_with_offset = exif_datetime(value) + offset_string(value)

    args = [
        "-api", "QuickTimeUTC=1",
        "-QuickTime:CreateDate=" + utc_date,
        "-QuickTime:TrackCreateDate=" + utc_date,
        "-QuickTime:MediaCreateDate=" + utc_date,
        "-Keys:CreationDate=" + local_with_offset,
        "-XMP-xmp:CreateDate=" + iso_datetime(value),
    ]
    run_exiftool(exiftool, "-overwrite_original", *args, str(path))


def set_other_video_dates(
    exiftool: str, path: Path, value: dt.datetime
) -> None:
    run_exiftool(
        exiftool,
        "-overwrite_original",
        "-XMP-xmp:CreateDate=" + iso_datetime(value),
        str(path),
    )


def set_filesystem_mtime(path: Path, value: dt.datetime) -> None:
    stat = path.stat()
    ns = int(value.timestamp() * 1_000_000_000)
    os.utime(
        path,
        ns=(ns, ns),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Set creation-date metadata on an image or video and set "
            "its filesystem modification time. A timezone-less timestamp "
            "is interpreted as UTC."
        ),
        epilog=(
            "Examples:\n"
            "  %(prog)s photo.jpg 2022-05-20T14:31:15\n"
            "  %(prog)s video.mp4 2022-05-20T14:31:15Z\n"
            "  %(prog)s photo.heic 2022-05-20T14:31:15+03:00"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("file", type=Path, help="Image or video file")
    parser.add_argument(
        "time",
        type=parse_datetime,
        help="Creation date/time (ISO 8601; timezone defaults to UTC)",
    )
    parser.add_argument(
        "--exiftool",
        default="exiftool",
        help="ExifTool executable (default: exiftool)",
    )
    args = parser.parse_args()

    path = args.file.expanduser()
    if not path.is_file():
        parser.error(f"File does not exist or is not a regular file: {path}")

    exiftool = shutil.which(args.exiftool)
    if not exiftool:
        parser.error(f"ExifTool executable not found: {args.exiftool}")

    try:
        file_type, mime_type = get_file_type(exiftool, path)

        if mime_type.startswith("image/"):
            set_image_dates(exiftool, path, args.time)
            kind = "image"
        elif mime_type.startswith("video/"):
            if file_type in QUICKTIME_TYPES:
                set_quicktime_video_dates(exiftool, path, args.time)
            else:
                set_other_video_dates(exiftool, path, args.time)
            kind = "video"
        else:
            raise ValueError(
                f"Unsupported file type: {file_type or 'unknown'} "
                f"({mime_type or 'unknown MIME type'})"
            )
        set_filesystem_mtime(path, args.time)
    except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        try:
            set_filesystem_mtime(path, args.time)
        except (RuntimeError, ValueError, OSError):
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


    print(f"Updated {kind}: {path}")
    print(f"Creation date: {args.time.isoformat()}")
    print(f"Filesystem modification time: {args.time.timestamp():.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

