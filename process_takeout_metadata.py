#!/usr/bin/env python3
"""Compare Google Photos Takeout JSON metadata with image and video metadata.

The script processes immediate subfolders of the supplied directory. It writes
per-media diff reports (in diff mode) and global summary/path lists in the
output directory.

Requirements: Python 3.10+ and exiftool.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff",
    ".bmp", ".gif", ".webp", ".avif", ".dng", ".cr2", ".cr3",
    ".nef", ".nrw", ".arw", ".srf", ".sr2", ".rw2", ".orf",
    ".raf", ".pef", ".3fr", ".fff", ".iiq",
}

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".qt",
    ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".mpg",
    ".mpeg", ".m2v", ".ogv", ".vob", ".ts", ".wmv",
    ".asf", ".flv",
}

MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


def corrected_webp_name(image_file: Path) -> str | None:
    """Return a .webp name for a WebP container mislabeled as JPEG."""
    if image_file.suffix.lower() not in {".jpg", ".jpeg"}:
        return None
    try:
        with image_file.open("rb") as file:
            header = file.read(12)
    except OSError as error:
        log("warning", f"Could not inspect image format for {image_file}: {error}")
        return None
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return f"{image_file.stem}.webp"
    return None


def is_jpeg_named_png(image_file: Path) -> bool:
    """Identify JPEG bytes stored under a .png name."""
    if image_file.suffix.lower() != ".png":
        return False
    try:
        with image_file.open("rb") as file:
            return file.read(3) == b"\xff\xd8\xff"
    except OSError as error:
        log("warning", f"Could not inspect image format for {image_file}: {error}")
        return False


def corrected_image_name(image_file: Path) -> str | None:
    webp_name = corrected_webp_name(image_file)
    if webp_name is not None:
        return webp_name
    if is_jpeg_named_png(image_file):
        return f"{image_file.stem}.jpg"
    if image_file.suffix.lower() in {".heic", ".heif"}:
        try:
            with image_file.open("rb") as file:
                if file.read(3) == b"\xff\xd8\xff":
                    return f"{image_file.stem}.jpg"
        except OSError as error:
            log("warning", f"Could not inspect image format for {image_file}: {error}")
    if image_file.suffix.lower() in {".jpg", ".jpeg"}:
        try:
            with image_file.open("rb") as file:
                if file.read(8) == b"\x89PNG\r\n\x1a\n":
                    return f"{image_file.stem}.png"
        except OSError as error:
            log("warning", f"Could not inspect image format for {image_file}: {error}")
    if image_file.suffix.lower() in {".mkv", ".mov"}:
        try:
            with image_file.open("rb") as file:
                header = file.read(12)
            if header[4:8] == b"ftyp" and header[8:12] != b"qt  ":
                return f"{image_file.stem}.mp4"
        except OSError as error:
            log("warning", f"Could not inspect video format for {image_file}: {error}")
    if re.search(r"\.MP(?:~\d+)?$", image_file.name, re.IGNORECASE):
        try:
            with image_file.open("rb") as file:
                if file.read(8)[4:8] == b"ftyp":
                    return f"{image_file.name}.mp4"
        except OSError as error:
            log("warning", f"Could not inspect motion video for {image_file}: {error}")
    return None


def repair_action(image_file: Path, corrected_name: str | None) -> str | None:
    if corrected_name is not None:
        if corrected_name.endswith(".webp"):
            return "webp_rename"
        if corrected_name.endswith(".png"):
            return "png_rename"
        if corrected_name.endswith(".mp4"):
            return "mp4_rename"
        return "jpeg_rename"
    if image_file.suffix.lower() == ".gif" and find_metadata_file(
        image_file.parent, image_file
    ) is not None:
        return "gif_timezone"
    if numbered_sidecar(image_file.parent, image_file) is not None:
        return "numbered_sidecar"
    if (
        image_file.suffix.lower() in IMAGE_EXTENSIONS
        and image_file.stem.endswith("-edited")
        and find_direct_metadata_file(image_file.parent, image_file) is None
        and find_metadata_file(image_file.parent, image_file) is not None
    ):
        return "edited_metadata"
    return None


def file_sha256(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()

# Short ExifTool tag names are used both for reading and writing.
EXIF_TAGS = (
    "Title",
    "Description",
    "CreateDate",
    "DateTimeOriginal",
    "OffsetTimeDigitized",
    "OffsetTimeOriginal",
    "GPSLatitude",
    "GPSLongitude",
    "GPSAltitude",
    "FileModifyDate",
    "FileCreateDate",
    "FileType",
)

VIDEO_TAGS = (
    "FileType",
    "QuickTime:CreateDate",
    "QuickTime:TrackCreateDate",
    "QuickTime:MediaCreateDate",
    "XMP:CreateDate",
    "XMP:Title",
    "XMP:Description",
    "XMP:GPSLatitude",
    "XMP:GPSLongitude",
    "XMP:GPSAltitude",
    "FileModifyDate",
    "FileCreateDate",
)

USE_COLOR = sys.stdout.isatty()
COLORS = {
    "red": "\033[0;31m",
    "green": "\033[0;32m",
    "yellow": "\033[1;33m",
    "blue": "\033[0;34m",
    "reset": "\033[0m",
}


def log(level: str, message: str) -> None:
    labels = {
        "info": "INFO",
        "success": "SUCCESS",
        "warning": "WARNING",
        "error": "ERROR",
    }
    color = {
        "info": "blue",
        "success": "green",
        "warning": "yellow",
        "error": "red",
    }[level]
    prefix = f"[{labels[level]}]"
    if USE_COLOR:
        prefix = f"{COLORS[color]}{prefix}{COLORS['reset']}"
    print(f"{prefix} {message}")


def get_nested(data: dict[str, Any], *keys: str) -> Any:
    """Return a nested JSON value, or None if a key/path is absent."""
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def has_value(value: Any) -> bool:
    """Return whether a JSON value is present and not an empty string."""
    return value is not None and value != ""


def exif_date(timestamp: Any) -> str | None:
    """Format a Unix timestamp as a UTC EXIF date/time."""
    if not has_value(timestamp):
        return None
    try:
        return datetime.fromtimestamp(
            float(timestamp), tz=timezone.utc
        ).strftime("%Y:%m:%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def exif_value(value: Any) -> str:
    """Convert a JSON scalar to the string expected by ExifTool."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def as_number(value: Any) -> float | None:
    if not has_value(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def build_desired_metadata(
    metadata: dict[str, Any], image_file_name: str
) -> dict[str, str]:
    """Build the tag values the Takeout JSON would write to the image."""
    desired: dict[str, str] = {}

    title = metadata.get("title")
    if has_value(title) and exif_value(title).casefold() != image_file_name.casefold():
        desired["Title"] = exif_value(title)

    description = metadata.get("description")
    if has_value(description):
        desired["Description"] = exif_value(description)

    photo_taken_date = exif_date(get_nested(metadata, "photoTakenTime", "timestamp"))
    if photo_taken_date:
        # Use the actual photo-taken time for both tags. creationTime is the
        # Google Photos upload/import time and must not replace the capture date.
        desired["CreateDate"] = photo_taken_date
        desired["DateTimeOriginal"] = photo_taken_date
        desired["OffsetTimeDigitized"] = "+00:00"
        desired["OffsetTimeOriginal"] = "+00:00"
        desired["FileModifyDate"] = photo_taken_date + "+00:00"
        desired["FileCreateDate"] = photo_taken_date + "+00:00"

    latitude = as_number(get_nested(metadata, "geoData", "latitude"))
    longitude = as_number(get_nested(metadata, "geoData", "longitude"))
    altitude = as_number(get_nested(metadata, "geoData", "altitude"))

    # Google Takeout uses 0/0 (often with altitude 0) as a placeholder for
    # missing coordinates. Ignore that placeholder, but retain a legitimate
    # zero latitude OR zero longitude when the other coordinate is non-zero.
    if latitude is not None and longitude is not None:
        if not (latitude == 0.0 and longitude == 0.0):
            desired["GPSLatitude"] = exif_value(get_nested(metadata, "geoData", "latitude"))
            desired["GPSLongitude"] = exif_value(get_nested(metadata, "geoData", "longitude"))
            # A zero altitude is also a common Takeout placeholder.
            if altitude is not None and altitude != 0.0:
                desired["GPSAltitude"] = exif_value(get_nested(metadata, "geoData", "altitude"))

    return desired


def build_desired_gif_metadata(metadata: dict[str, Any], name: str) -> dict[str, str]:
    desired = build_desired_metadata(metadata, name)
    photo_taken_date = exif_date(get_nested(metadata, "photoTakenTime", "timestamp"))
    for tag in (
        "CreateDate", "DateTimeOriginal", "OffsetTimeDigitized", "OffsetTimeOriginal"
    ):
        desired.pop(tag, None)
    if photo_taken_date:
        xmp_date = photo_taken_date.replace(":", "-", 2).replace(" ", "T") + "Z"
        desired["XMP:CreateDate"] = xmp_date
        desired["XMP:DateTimeOriginal"] = xmp_date
    return desired


def build_desired_video_metadata(
    metadata: dict[str, Any], video_file_name: str
) -> dict[str, str]:
    """Build QuickTime and XMP metadata values for a video."""
    desired: dict[str, str] = {}

    title = metadata.get("title")
    if has_value(title) and exif_value(title).casefold() != video_file_name.casefold():
        desired["XMP:Title"] = exif_value(title)

    description = metadata.get("description")
    if has_value(description):
        desired["XMP:Description"] = exif_value(description)

    photo_taken_date = exif_date(get_nested(metadata, "photoTakenTime", "timestamp"))
    if photo_taken_date:
        # QuickTime's creation timestamps are UTC when QuickTimeUTC=1 is used.
        desired["QuickTime:CreateDate"] = photo_taken_date
        desired["QuickTime:TrackCreateDate"] = photo_taken_date
        desired["QuickTime:MediaCreateDate"] = photo_taken_date
        desired["XMP:CreateDate"] = photo_taken_date.replace(":", "-", 2).replace(" ", "T") + "Z"
        desired["FileModifyDate"] = photo_taken_date + "+00:00"
        desired["FileCreateDate"] = photo_taken_date + "+00:00"

    latitude = as_number(get_nested(metadata, "geoData", "latitude"))
    longitude = as_number(get_nested(metadata, "geoData", "longitude"))
    altitude = as_number(get_nested(metadata, "geoData", "altitude"))
    if latitude is not None and longitude is not None:
        if not (latitude == 0.0 and longitude == 0.0):
            desired["XMP:GPSLatitude"] = exif_value(latitude)
            desired["XMP:GPSLongitude"] = exif_value(longitude)
            if altitude is not None and altitude != 0.0:
                desired["XMP:GPSAltitude"] = exif_value(altitude)

    return desired


def read_image_metadata(image_file: Path) -> dict[str, Any] | None:
    """Read the existing values for the tags this script may change."""
    command = [
        "exiftool",
        "-j",
        "-s",
        "-n",
        *(f"-{tag}" for tag in EXIF_TAGS),
        "--",
        str(image_file),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        log("error", f"Could not run exiftool for {image_file}: {error}")
        return None

    if result.returncode != 0:
        detail = result.stderr.strip() or f"exiftool exited with status {result.returncode}"
        log("warning", f"Could not read metadata from {image_file.name}: {detail}")
        return None

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        log("warning", f"Could not parse exiftool output for {image_file.name}: {error}")
        return None

    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        log("warning", f"Unexpected exiftool output for {image_file.name}")
        return None

    metadata = data[0]
    if not metadata.get("FileType"):
        log("warning", f"ExifTool did not recognize the media format: {image_file}")
        return None
    return metadata


def read_video_metadata(video_file: Path) -> dict[str, Any] | None:
    """Read QuickTime/XMP and filesystem metadata from a video."""
    command = [
        "exiftool",
        "-api", "QuickTimeUTC=1",
        "-j", "-s", "-n", "-G0",
        *(f"-{tag}" for tag in VIDEO_TAGS),
        "--",
        str(video_file),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        log("error", f"Could not run exiftool for {video_file}: {error}")
        return None

    if result.returncode != 0:
        detail = result.stderr.strip() or f"exiftool exited with status {result.returncode}"
        log("warning", f"Could not read metadata from {video_file.name}: {detail}")
        return None

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        log("warning", f"Could not parse exiftool output for {video_file.name}: {error}")
        return None

    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        log("warning", f"Unexpected exiftool output for {video_file.name}")
        return None

    metadata = data[0]
    file_type = metadata.get("FileType") or metadata.get("File:FileType")
    if not file_type:
        log("warning", f"ExifTool did not recognize the video format: {video_file}")
        return None
    metadata["FileType"] = file_type
    # -G0 prefixes filesystem tags with their group in the JSON output.
    for tag in ("FileModifyDate", "FileCreateDate"):
        grouped_tag = f"File:{tag}"
        if tag not in metadata and grouped_tag in metadata:
            metadata[tag] = metadata[grouped_tag]
    return metadata


def parse_filesystem_datetime(value: Any) -> datetime | None:
    """Parse an ExifTool filesystem date, preserving its timezone when present."""
    if value is None:
        return None
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]

    text_value = str(value).strip()
    if not text_value:
        return None

    # ExifTool uses YYYY:MM:DD for filesystem dates, while fromisoformat
    # expects YYYY-MM-DD. Only normalize the date prefix, not the time.
    if len(text_value) >= 10 and text_value[4] == ":" and text_value[7] == ":":
        text_value = (
            text_value[:4] + "-" + text_value[5:7] + "-" + text_value[8:]
        )
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(text_value.replace(" ", "T", 1))
    except ValueError:
        return None

    # A timezone-less FileModifyDate is expressed in the machine's local zone.
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def parse_video_datetime(value: Any) -> datetime | None:
    """Parse QuickTime dates; QuickTimeUTC=1 means an unzoned value is UTC."""
    parsed = parse_filesystem_datetime(value)
    if parsed is None:
        parsed = parse_exif_datetime(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_exif_datetime(value: Any) -> datetime | None:
    """Parse an EXIF wall-clock timestamp without assuming a timezone."""
    if value is None:
        return None
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    text_value = str(value)
    for date_format in ("%Y:%m:%d %H:%M:%S.%f", "%Y:%m:%d %H:%M:%S"):
        try:
            return datetime.strptime(text_value, date_format)
        except ValueError:
            pass
    return None


def parse_exif_offset(value: Any):
    """Parse an EXIF UTC offset such as +08:00 or -05:30."""
    if value is None:
        return None
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    value = str(value)
    if len(value) != 6 or value[0] not in "+-" or value[3] != ":":
        return None
    try:
        hours = int(value[1:3])
        minutes = int(value[4:6])
    except ValueError:
        return None
    if hours > 23 or minutes > 59:
        return None
    from datetime import timedelta
    delta = timedelta(hours=hours, minutes=minutes)
    if value[0] == "-":
        delta = -delta
    return timezone(delta)


def format_exif_offset(value: Any) -> str:
    """Format a timezone offset as an EXIF +/-HH:MM string."""
    total_minutes = int(value.utcoffset(None).total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    hours, minutes = divmod(total_minutes, 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def infer_timezone(
    current: dict[str, Any], desired_utc_date: str
) -> timezone | None:
    """Use an existing EXIF offset, or infer one from a +/-12h wall-time delta."""
    desired_datetime = parse_exif_datetime(desired_utc_date)
    if desired_datetime is None:
        return None

    # An explicit offset is authoritative when paired with an existing date.
    for date_tag, offset_tag in (
        ("DateTimeOriginal", "OffsetTimeOriginal"),
        ("CreateDate", "OffsetTimeDigitized"),
    ):
        current_datetime = parse_exif_datetime(current.get(date_tag))
        current_timezone = parse_exif_offset(current.get(offset_tag))
        if current_datetime is not None and current_timezone is not None:
            return current_timezone

    # If the offset is absent, the existing wall-clock date can reveal it.
    # Keep this consistent with classify_date_difference(): only infer within
    # the already-established +/-12-hour timezone-difference window.
    for date_tag in ("DateTimeOriginal", "CreateDate"):
        current_datetime = parse_exif_datetime(current.get(date_tag))
        if current_datetime is None:
            continue
        offset_seconds = (current_datetime - desired_datetime).total_seconds()
        if 0 < abs(offset_seconds) <= 12 * 3600:
            from datetime import timedelta
            return timezone(timedelta(seconds=int(offset_seconds)))

    return None


def date_instant_equal(
    current_date: Any, current_offset: Any, desired_utc_date: str
) -> bool | None:
    """Compare instants; None means the existing EXIF timezone is unknown."""
    current_datetime = parse_exif_datetime(current_date)
    current_timezone = parse_exif_offset(current_offset)
    if current_datetime is None:
        return False
    if current_timezone is None:
        return None
    current_instant = current_datetime.replace(tzinfo=current_timezone).astimezone(timezone.utc)
    try:
        desired_datetime = datetime.strptime(
            desired_utc_date, "%Y:%m:%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    # Takeout timestamps are generally whole seconds; camera EXIF may retain
    # fractional seconds. A two-second tolerance avoids needless rewrites.
    return abs((current_instant - desired_datetime).total_seconds()) <= 2


def values_equal(tag: str, current: Any, desired: str) -> bool:
    """Compare ExifTool's current value with a value we intend to write."""
    if current is None:
        return False

    if tag in {"XMP:CreateDate", "XMP:DateTimeOriginal"}:
        current_date = parse_filesystem_datetime(current)
        desired_date = parse_filesystem_datetime(desired)
        if current_date is not None and desired_date is not None:
            return abs((current_date - desired_date).total_seconds()) <= 2

    if tag.rsplit(":", 1)[-1] in {
        "GPSLatitude", "GPSLongitude", "GPSAltitude"
    }:
        current_number = as_number(current)
        desired_number = as_number(desired)
        if current_number is None or desired_number is None:
            return False

        tolerance = 1e-6 if tag != "GPSAltitude" else 1e-3
        return math.isclose(
            current_number,
            desired_number,
            rel_tol=0.0,
            abs_tol=tolerance,
        )

    if isinstance(current, list):
        if len(current) == 1:
            current = current[0]
        else:
            return False

    return str(current) == desired


def display_value(value: Any) -> str:
    if value is None:
        return "<not set>"
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def find_direct_metadata_file(folder: Path, image_file: Path) -> Path | None:
    """Find a sidecar attached directly to this media filename."""
    image_name = image_file.name
    image_base = image_file.stem
    candidates = (
        folder / f"{image_base}.suppl.json",
        folder / f"{image_base}.supplemental-metadata.json",
        folder / f"{image_name}.suppl.json",
        folder / f"{image_name}.supplemental-metadata.json",
    )
    direct = next((candidate for candidate in candidates if candidate.is_file()), None)
    return direct or numbered_sidecar(folder, image_file)


def numbered_sidecar(folder: Path, image_file: Path) -> Path | None:
    """Match image(1).jpg with image.jpg.supplemental-metadata(1).json."""
    match = re.fullmatch(r"(.+)\((\d+)\)(\.[^.]+)", image_file.name)
    if match is None:
        return None
    base_name = match.group(1) + match.group(3)
    number = match.group(2)
    candidates = (
        folder / f"{base_name}.supplemental-metadata({number}).json",
        folder / f"{base_name}.suppl({number}).json",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def find_metadata_file(folder: Path, image_file: Path) -> Path | None:
    """Use an edited image's original sidecar when it has none of its own."""
    direct = find_direct_metadata_file(folder, image_file)
    if direct is not None:
        return direct
    if image_file.suffix.lower() in IMAGE_EXTENSIONS and image_file.stem.endswith("-edited"):
        original = image_file.with_name(
            image_file.stem[:-len("-edited")] + image_file.suffix
        )
        if original.is_file():
            return find_direct_metadata_file(folder, original)
    return None


def find_motion_photo_metadata_file(video_file: Path) -> Path | None:
    """Find the Takeout JSON attached to the companion Motion Photo JPEG."""
    companion_jpeg = Path(f"{video_file}.jpg")
    if companion_jpeg.is_file():
        sidecar = find_metadata_file(video_file.parent, companion_jpeg)
        if sidecar is not None:
            return sidecar

    # Some exports may provide metadata directly for the video component.
    return find_metadata_file(video_file.parent, video_file)


def load_sidecar(json_file: Path) -> dict[str, Any] | None:
    try:
        with json_file.open("r", encoding="utf-8") as file:
            metadata = json.load(file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        log("warning", f"Could not read metadata file {json_file.name}: {error}")
        return None

    if not isinstance(metadata, dict):
        log("warning", f"Metadata file does not contain a JSON object: {json_file.name}")
        return None
    return metadata


def make_exiftool_command(image_file: Path, changes: list[tuple[str, Any, str]]) -> str:
    """Return a shell-escaped command that applies only the reported changes."""
    command = ["exiftool", "-overwrite_original"]
    command.extend(f"-{tag}={desired}" for tag, _current, desired in changes)
    command.extend(("--", str(image_file)))
    return shlex.join(command)


def apply_metadata(image_file: Path, changes: list[tuple[str, Any, str]]) -> bool:
    """Apply image metadata and set filesystem modification time last."""
    command = ["exiftool", "-overwrite_original"]
    command.extend(
        f"-{tag}={desired}"
        for tag, _current, desired in changes
        if tag != "FileModifyDate"
    )
    command.extend(("--", str(image_file)))
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        log("error", f"Could not run exiftool for {image_file}: {error}")
        return False
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        log("error", f"ExifTool failed for {image_file}: {detail}")
        return False

    modify_date = next(
        (value for tag, _current, value in changes if tag == "FileModifyDate"),
        None,
    )
    if modify_date:
        parsed = parse_filesystem_datetime(modify_date)
        if parsed is None:
            log("error", f"Could not parse FileModifyDate for {image_file}: {modify_date}")
            return False
        try:
            stat = image_file.stat()
            os.utime(image_file, (stat.st_atime, parsed.timestamp()))
        except OSError as error:
            log("error", f"Could not set FileModifyDate for {image_file}: {error}")
            return False

    return True


def copy_image(source: Path, destination: Path) -> bool:
    """Copy an image, logging any filesystem error."""
    try:
        shutil.copy2(source, destination)
    except OSError as error:
        log("error", f"Could not copy {source} to {destination}: {error}")
        return False
    return True


def apply_filesystem_metadata(
    media_file: Path, desired: dict[str, str]
) -> bool:
    """Set filesystem creation/modification dates without media-format support."""
    success = True

    create_date = desired.get("FileCreateDate")
    if create_date:
        command = [
            "exiftool", "-overwrite_original",
            f"-FileCreateDate={create_date}",
            "--", str(media_file),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False)
        except OSError as error:
            log("error", f"Could not set FileCreateDate for {media_file}: {error}")
            result = None

        creation_date_set = False
        if result is not None and result.returncode == 0:
            # Confirm the filesystem value actually changed. Some ExifTool/file
            # format combinations can return success without changing birthtime.
            try:
                verification = subprocess.run(
                    ["exiftool", "-j", "-s", "-FileCreateDate", "--", str(media_file)],
                    capture_output=True, text=True, check=False,
                )
            except OSError:
                verification = None

            if verification is not None and verification.returncode == 0:
                try:
                    values = json.loads(verification.stdout)
                    actual = values[0].get("FileCreateDate") if values else None
                    actual_dt = parse_filesystem_datetime(actual)
                    desired_dt = parse_filesystem_datetime(create_date)
                    creation_date_set = (
                        actual_dt is not None
                        and desired_dt is not None
                        and abs((actual_dt - desired_dt).total_seconds()) <= 2
                    )
                except (json.JSONDecodeError, IndexError, AttributeError, TypeError):
                    creation_date_set = False

        if not creation_date_set:
            # On macOS, SetFile can update the birth/creation time even when
            # ExifTool cannot parse the media container.
            setfile = shutil.which("SetFile")
            if setfile:
                parsed_create = parse_filesystem_datetime(create_date)
                if parsed_create is not None:
                    setfile_date = parsed_create.astimezone().strftime("%m/%d/%Y %H:%M:%S")
                    try:
                        fallback = subprocess.run(
                            [setfile, "-d", setfile_date, str(media_file)],
                            capture_output=True, text=True, check=False,
                        )
                    except OSError as error:
                        log("error", f"Could not run SetFile for {media_file}: {error}")
                        fallback = None
                    creation_date_set = fallback is not None and fallback.returncode == 0

            if not creation_date_set:
                detail = (
                    result.stderr.strip()
                    if result is not None and result.stderr.strip()
                    else "neither ExifTool nor SetFile could set the creation date"
                )
                log("warning", f"Could not set file creation date for {media_file}: {detail}")
                success = False

    modify_date = desired.get("FileModifyDate")
    if modify_date:
        parsed_modify = parse_filesystem_datetime(modify_date)
        if parsed_modify is None:
            log("error", f"Could not parse FileModifyDate for {media_file}: {modify_date}")
            success = False
        else:
            try:
                stat = media_file.stat()
                os.utime(media_file, (stat.st_atime, parsed_modify.timestamp()))
            except OSError as error:
                log("error", f"Could not set FileModifyDate for {media_file}: {error}")
                success = False

    return success


def compare_metadata(
    image_file: Path,
    desired: dict[str, str],
    current: dict[str, Any],
) -> tuple[list[tuple[str, Any, str]], str | None]:
    """Return required tag changes and any detected timezone-difference category."""

    date_pairs = {
        "CreateDate": "OffsetTimeDigitized",
        "DateTimeOriginal": "OffsetTimeOriginal",
    }
    changes: list[tuple[str, Any, str]] = []
    timezone_category = None

    # Takeout timestamps are UTC instants. Prefer an existing EXIF offset;
    # otherwise infer the local offset from an existing wall-clock date when
    # its difference from the Takeout timestamp is within +/-12 hours.
    capture_timezone = infer_timezone(current, desired.get("DateTimeOriginal", ""))

    for tag, desired_value in desired.items():
        current_value = current.get(tag)

        if tag in {"FileModifyDate", "FileCreateDate"}:
            current_dt = parse_filesystem_datetime(current_value)
            desired_dt = parse_filesystem_datetime(desired_value)
            if current_dt is not None and desired_dt is not None:
                if abs((current_dt - desired_dt).total_seconds()) <= 2:
                    continue
            elif current_value is not None and str(current_value) == desired_value:
                continue
            changes.append((tag, current_value, desired_value))
            continue

        if tag in date_pairs:
            offset_tag = date_pairs[tag]
            current_offset = current.get(offset_tag)
            comparison = date_instant_equal(
                current_value, current_offset, desired_value
            )

            category = classify_date_difference(
                tag, image_file, current_value, comparison, desired_value
            )
            timezone_category = category or timezone_category

            # Write the Takeout instant in the inferred local timezone instead
            # of incorrectly labelling its UTC wall time as local time.
            if capture_timezone is not None:
                utc_datetime = parse_exif_datetime(desired_value)
                local_datetime = utc_datetime.replace(tzinfo=timezone.utc).astimezone(
                    capture_timezone
                ).replace(tzinfo=None)
                local_value = local_datetime.strftime("%Y:%m:%d %H:%M:%S")
                local_offset = format_exif_offset(capture_timezone)
            else:
                # No reliable local timezone is available. Keep the timestamp
                # in UTC and label it explicitly rather than inventing an offset.
                local_value = desired_value
                local_offset = "+00:00"

            # If the existing date already represents the same instant, keep
            # its wall-clock representation and offset untouched.
            if comparison is not True:
                add_change(changes, tag, current_value, local_value)
            if comparison is not True or current_offset is None:
                add_change(changes, offset_tag, current_offset, local_offset)
            continue

        if tag in date_pairs.values():
            # Offset tags are handled together with their date tags.
            continue

        add_change(changes, tag, current_value, desired_value)

    return changes, timezone_category


def add_change(
    changes: list[tuple[str, Any, str]],
    tag: str,
    current: Any,
    desired: str,
) -> None:
    """Append a tag change only when the current value differs."""
    if not values_equal(tag, current, desired):
        changes.append((tag, current, desired))


def classify_date_difference(
    tag: str,
    image_file: Path,
    current_value: Any,
    comparison: bool | None,
    desired_value: str,
) -> str | None:
    """Classify a date mismatch and log why Google Takeout's date will be used."""
    current_datetime = parse_exif_datetime(current_value)
    if current_datetime is None:
        if comparison is None:
            log(
                "warning",
                f"{tag} for {image_file.name}: no usable current date or timezone. "
                "Using Google photoTakenTime.",
            )
        return None

    try:
        desired_datetime = datetime.strptime(
            desired_value, "%Y:%m:%d %H:%M:%S"
        )
    except ValueError:
        return None

    delta_hours = (current_datetime - desired_datetime).total_seconds() / 3600
    if 0.25 <= abs(delta_hours) <= 12:
        category = "timezone_within_12h"
        level = "info"
        message = "recording as a likely timezone difference."
    elif abs(delta_hours) > 12:
        category = "timezone_over_12h"
        level = "warning"
        message = "recording separately as over 12 hours."
    elif comparison is None:
        log(
            "info",
            f"{tag} for {image_file.name}: timezone offset is missing; "
            "normalizing using Google photoTakenTime.",
        )
        return None
    else:
        return None

    log(
        level,
        f"{tag} for {image_file.name}: {delta_hours:+.2f}h wall-clock difference; "
        f"{message}",
    )
    return category


def write_diff_report(
    image_file: Path,
    sidecar: Path | None,
    output_folder: Path,
    changes: list[tuple[str, Any, str]],
    output_name: str | None = None,
    destination_folder: Path | None = None,
) -> bool:
    """Write a per-image report containing the proposed metadata changes."""
    destination = (destination_folder or output_folder) / (output_name or image_file.name)
    diff_file = output_folder / f"{destination.name}.diff.txt"
    lines = [
        f"Media: {image_file}",
        f"JSON:  {sidecar if sidecar else '<not found>'}",
        f"Output: {destination}",
        "",
        "Changes:",
    ]

    if destination.name != image_file.name:
        lines.append(f"  Filename: {image_file.name} -> {destination.name}")

    for tag, current_value, desired_value in changes:
        lines.extend((
            f"  {tag}",
            f"    Current file value: {display_value(current_value)}",
            f"    JSON-derived value: {display_value(desired_value)}",
        ))

    lines.extend(("", "Commands to apply these changes:"))
    if destination_folder is not None or destination.name != image_file.name:
        lines.append(f"  {shlex.join(['cp', '--', str(image_file), str(destination)])}")
    if changes:
        lines.append(f"  {make_exiftool_command(destination if output_name else image_file, changes)}")
    lines.append("")

    try:
        diff_file.write_text("\n".join(lines), encoding="utf-8")
    except OSError as error:
        log("error", f"Could not write diff report {diff_file}: {error}")
        return False

    log("success", f"Wrote diff: {diff_file}")
    return True


def process_fallback_file(
    media_file: Path,
    output_folder: Path,
    write_mode: str,
    reports: dict[str, list[str]],
    *,
    sidecar_override: Path | None = None,
    output_name: str | None = None,
) -> tuple[bool, bool, bool, bool]:
    """Copy an unrecognized file and apply only filesystem dates from Takeout."""
    source_path = str(media_file.resolve())
    output_file = output_folder / (output_name or media_file.name)
    reports["all"].append(source_path)
    reports["failed_to_recognize"].append(source_path)

    sidecar = sidecar_override or find_metadata_file(media_file.parent, media_file)
    if sidecar is None:
        if write_mode == "image" and not copy_image(media_file, output_file):
            return False, False, False, True
        return False, False, False, False

    metadata = load_sidecar(sidecar)
    if write_mode != "image":
        return True, False, False, metadata is None

    if not copy_image(media_file, output_file):
        return True, False, False, True

    if metadata is None:
        return True, False, False, False

    # Unknown formats must never receive EXIF/QuickTime/XMP writes. Only set
    # filesystem timestamps, which do not depend on the media file format.
    desired = build_desired_metadata(metadata, media_file.name)
    has_filesystem_dates = any(
        tag in desired for tag in ("FileModifyDate", "FileCreateDate")
    )
    if not has_filesystem_dates:
        return True, False, False, False

    filesystem_ok = apply_filesystem_metadata(output_file, desired)
    if filesystem_ok:
        reports["changed"].append(str(output_file.resolve()))
    return True, False, filesystem_ok, not filesystem_ok


def process_image(
    image_file: Path,
    output_folder: Path,
    write_mode: str,
    reports: dict[str, list[str]],
    *,
    output_name: str | None = None,
    operation_folder: Path | None = None,
) -> tuple[bool, bool, bool, bool]:
    """Process one image; return sidecar, changed, written, and failed flags."""
    image_path = str(image_file.resolve())
    output_image = output_folder / (output_name or image_file.name)
    renamed = output_image.name != image_file.name
    reports["all"].append(image_path)

    # Check recognition independently of whether a JSON sidecar exists, so
    # every unsupported/corrupt media file is included in the report.
    current = read_image_metadata(image_file)
    if current is None:
        if write_mode == "prepare":
            return False, renamed, False, True
        return process_fallback_file(
            image_file, output_folder, write_mode, reports, output_name=output_name
        )
    if image_file.suffix.lower() == ".gif":
        current["XMP:CreateDate"] = current.get("CreateDate")
        current["XMP:DateTimeOriginal"] = current.get("DateTimeOriginal")

    sidecar = find_metadata_file(image_file.parent, image_file)
    if sidecar is None:
        if write_mode in {"image", "prepare"}:
            copied = copy_image(image_file, output_image)
            if copied and write_mode == "prepare":
                copied = write_diff_report(
                    image_file, None, operation_folder, [], output_name,
                    output_folder,
                )
            if copied and renamed:
                reports["changed"].append(str(output_image.resolve()))
            return False, renamed, False, not copied
        if renamed and not write_diff_report(image_file, None, output_folder, [], output_name):
            return False, True, False, True
        return False, renamed, False, False

    metadata = load_sidecar(sidecar)
    if metadata is None:
        if write_mode in {"image", "prepare"}:
            copied = copy_image(image_file, output_image)
            return True, False, False, not copied
        return True, False, False, True

    desired = (
        build_desired_gif_metadata(metadata, image_file.name)
        if image_file.suffix.lower() == ".gif"
        else build_desired_metadata(metadata, image_file.name)
    )
    changes, timezone_category = compare_metadata(image_file, desired, current or {})
    if timezone_category:
        reports[timezone_category].append(image_path)

    if changes:
        log("warning", f"Found {len(changes)} changed tag(s): {image_file.name}")

    if write_mode in {"image", "prepare"}:
        if not copy_image(image_file, output_image):
            return True, bool(changes) or renamed, False, True
        if changes and not apply_metadata(output_image, changes):
            return True, True, False, True
        if write_mode == "prepare" and not write_diff_report(
            image_file, sidecar, operation_folder, changes, output_name,
            output_folder,
        ):
            return True, True, False, True
        if changes or renamed:
            reports["changed"].append(str(output_image.resolve()))
        log("success", f"Wrote updated image: {output_image}")
        return True, bool(changes) or renamed, bool(changes), False

    if (changes or renamed) and not write_diff_report(
        image_file, sidecar, output_folder, changes, output_name
    ):
        return True, True, False, True

    return True, bool(changes) or renamed, False, False


def compare_video_metadata(
    desired: dict[str, str], current: dict[str, Any]
) -> list[tuple[str, Any, str]]:
    """Compare QuickTime/XMP values, allowing a two-second date tolerance."""
    changes: list[tuple[str, Any, str]] = []
    date_tags = {
        "QuickTime:CreateDate",
        "QuickTime:TrackCreateDate",
        "QuickTime:MediaCreateDate",
        "XMP:CreateDate",
    }

    for tag, desired_value in desired.items():
        current_value = current.get(tag)
        if tag in {"FileModifyDate", "FileCreateDate"}:
            current_dt = parse_filesystem_datetime(current_value)
            desired_dt = parse_filesystem_datetime(desired_value)
            if current_dt is not None and desired_dt is not None:
                if abs((current_dt - desired_dt).total_seconds()) <= 2:
                    continue
            elif current_value is not None and str(current_value) == desired_value:
                continue
        elif tag in date_tags:
            current_dt = parse_video_datetime(current_value)
            desired_dt = parse_video_datetime(desired_value)
            if current_dt is not None and desired_dt is not None:
                if abs((current_dt - desired_dt).total_seconds()) <= 2:
                    continue
            elif values_equal(tag, current_value, desired_value):
                continue
        elif values_equal(tag, current_value, desired_value):
            continue

        changes.append((tag, current_value, desired_value))

    return changes


def apply_video_metadata(
    video_file: Path, changes: list[tuple[str, Any, str]]
) -> bool:
    """Write QuickTime/XMP metadata, then set filesystem mtime last."""
    command = ["exiftool", "-overwrite_original", "-api", "QuickTimeUTC=1"]
    command.extend(
        f"-{tag}={desired}"
        for tag, _current, desired in changes
        if tag != "FileModifyDate"
    )
    command.extend(("--", str(video_file)))

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        log("error", f"Could not run exiftool for {video_file}: {error}")
        return False
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        log("error", f"ExifTool failed for {video_file}: {detail}")
        return False

    modify_date = next(
        (value for tag, _current, value in changes if tag == "FileModifyDate"),
        None,
    )
    if modify_date:
        parsed = parse_filesystem_datetime(modify_date)
        if parsed is None:
            log("error", f"Could not parse FileModifyDate for {video_file}: {modify_date}")
            return False
        try:
            stat = video_file.stat()
            os.utime(video_file, (stat.st_atime, parsed.timestamp()))
        except OSError as error:
            log("error", f"Could not set FileModifyDate for {video_file}: {error}")
            return False

    return True


def process_video(
    video_file: Path,
    output_folder: Path,
    write_mode: str,
    reports: dict[str, list[str]],
    *,
    sidecar_override: Path | None = None,
    output_name: str | None = None,
    metadata_title_filename: str | None = None,
    operation_folder: Path | None = None,
) -> tuple[bool, bool, bool, bool]:
    """Process one video; return sidecar, changed, written, and failed flags."""
    video_path = str(video_file.resolve())
    output_video = output_folder / (output_name or video_file.name)
    renamed = output_video.name != video_file.name
    reports["all"].append(video_path)

    # Check recognition independently of whether a JSON sidecar exists.
    current = read_video_metadata(video_file)
    if current is None:
        if write_mode == "prepare":
            return False, renamed, False, True
        return process_fallback_file(
            video_file, output_folder, write_mode, reports,
            sidecar_override=sidecar_override, output_name=output_name,
        )

    sidecar = sidecar_override or find_metadata_file(video_file.parent, video_file)
    if sidecar is None:
        if write_mode in {"image", "prepare"}:
            copied = copy_image(video_file, output_video)
            if copied and write_mode == "prepare":
                copied = write_diff_report(
                    video_file, None, operation_folder, [], output_name, output_folder
                )
            if copied and renamed:
                reports["changed"].append(str(output_video.resolve()))
            return False, renamed, False, not copied
        if renamed and not write_diff_report(
            video_file, None, output_folder, [], output_name
        ):
            return False, True, False, True
        return False, renamed, False, False

    metadata = load_sidecar(sidecar)
    if metadata is None:
        if write_mode == "image":
            copied = copy_image(video_file, output_video)
            return True, False, False, not copied
        return True, False, False, True

    desired = build_desired_video_metadata(
        metadata, metadata_title_filename or video_file.name
    )
    if sidecar_override is not None:
        source_date = parse_filesystem_datetime(current.get("QuickTime:CreateDate"))
        takeout_date = parse_filesystem_datetime(desired.get("XMP:CreateDate"))
        if source_date is not None and takeout_date is not None:
            difference = (source_date - takeout_date).total_seconds()
            if abs(difference) > 2:
                log(
                    "warning",
                    f"Motion video date differs from its JPEG sidecar by "
                    f"{difference / 3600:+.2f}h: {video_file.name}",
                )
                reports["motion_video_time_conflict"].append(video_path)
    changes = compare_video_metadata(desired, current or {})
    if changes:
        log("warning", f"Found {len(changes)} changed tag(s): {video_file.name}")

    if write_mode in {"image", "prepare"}:
        if not copy_image(video_file, output_video):
            return True, bool(changes) or renamed, False, True
        if changes and not apply_video_metadata(output_video, changes):
            return True, True, False, True
        if write_mode == "prepare" and not write_diff_report(
            video_file, sidecar, operation_folder, changes, output_name, output_folder
        ):
            return True, True, False, True
        if changes or renamed:
            reports["changed"].append(str(output_video.resolve()))
        log("success", f"Wrote updated video: {output_video}")
        return True, bool(changes) or renamed, bool(changes), False

    if (changes or renamed) and not write_diff_report(
        video_file, sidecar, output_folder, changes, output_name
    ):
        return True, True, False, True
    return True, bool(changes) or renamed, False, False


def process_photo_folder(
    folder: Path, output_folder: Path, write_mode: str, reports: dict[str, list[str]],
    prepare_manifest: list[dict[str, str]] | None = None,
) -> tuple[int, int, int, int, int]:
    """Process one photo folder.

    Returns (media_seen, media_with_sidecars, media_needing_changes,
    media_metadata_written, media_failed).
    """
    log("info", f"Comparing metadata in: {folder}")
    if write_mode != "prepare":
        output_folder.mkdir(parents=True, exist_ok=True)
    media_files = sorted(
        (
            path for path in folder.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() != ".json"
            and not path.name.startswith("._")
        ),
        key=lambda path: path.name.casefold(),
    )

    sidecars = 0
    needing_changes = 0
    written = 0
    failed = 0
    skipped = 0
    old_names: list[str] = []
    corrected_by_file = {
        media_file: corrected_image_name(media_file) for media_file in media_files
    }
    action_by_file = {
        media_file: repair_action(media_file, corrected_by_file[media_file])
        for media_file in media_files
    }
    output_names = Counter(
        corrected_by_file[media_file] or media_file.name
        for media_file in media_files
    )
    corrected_names = Counter(
        name for name in corrected_by_file.values() if name is not None
    )
    for media_file in media_files:
        suffix = media_file.suffix.lower()
        corrected_name = corrected_by_file[media_file]
        action = action_by_file[media_file]
        output_name = corrected_name or media_file.name
        if write_mode == "prepare" and action is None:
            skipped += 1
            continue
        if write_mode == "prepare":
            old_names.append(media_file.name)
        if (
            (corrected_name is not None and corrected_names[corrected_name] > 1)
            or (write_mode == "image" and output_names[output_name] > 1)
        ):
            log("error", f"Multiple source files would produce {folder.name}/{output_name}")
            failed += 1
            if write_mode == "prepare" and prepare_manifest is not None:
                prepare_manifest.append({
                    "folder": folder.name,
                    "old_name": media_file.name,
                    "prepared": str(Path(folder.name) / output_name),
                    "action": action,
                    "status": "failed",
                })
            continue
        if write_mode == "prepare":
            if not output_folder.exists():
                output_folder.mkdir(parents=True, exist_ok=True)

        # In image mode, an existing destination means this source file has
        # already been copied/processed.
        output_file = output_folder / output_name
        if write_mode == "image" and output_file.exists():
            skipped += 1
            log("info", f"Skipping already processed file: {output_file}")
            continue

        operation_folder = None
        if write_mode == "prepare":
            operation_folder = (
                output_folder.parent / "operations" / "prepare" / folder.name
            )
            operation_folder.mkdir(parents=True, exist_ok=True)

        if re.search(r"\.MP(?:~\d+)?$", media_file.name, re.IGNORECASE) and corrected_name:
            # Pixel Motion Photo videos use the JSON attached to their JPEG pair.
            companion_jpeg = Path(f"{media_file}.jpg")
            sidecar = find_motion_photo_metadata_file(media_file)
            has_sidecar, changed, was_written, had_error = process_video(
                media_file,
                output_folder,
                write_mode,
                reports,
                sidecar_override=sidecar,
                output_name=output_name,
                metadata_title_filename=(
                    companion_jpeg.name if companion_jpeg.is_file() else media_file.name
                ),
                operation_folder=operation_folder,
            )
        elif suffix in VIDEO_EXTENSIONS or action == "mp4_rename":
            has_sidecar, changed, was_written, had_error = process_video(
                media_file, output_folder, write_mode, reports,
                output_name=output_name,
                operation_folder=operation_folder,
            )
        else:
            if suffix in IMAGE_EXTENSIONS:
                has_sidecar, changed, was_written, had_error = process_image(
                    media_file, output_folder, write_mode, reports,
                    output_name=output_name,
                    operation_folder=operation_folder,
                )
            else:
                has_sidecar, changed, was_written, had_error = process_fallback_file(
                    media_file, output_folder, write_mode, reports
                )
        sidecars += has_sidecar
        needing_changes += changed
        written += was_written
        source_sha256 = None
        if write_mode == "prepare" and not had_error:
            try:
                source_sha256 = file_sha256(media_file)
            except OSError as error:
                log("error", f"Could not hash {media_file}: {error}")
                had_error = True
        failed += had_error
        if write_mode == "prepare" and prepare_manifest is not None:
            entry = {
                "folder": folder.name,
                "old_name": media_file.name,
                "prepared": str(Path(folder.name) / output_name),
                "action": action,
                "status": "failed" if had_error else "ready",
            }
            if source_sha256 is not None:
                entry["source_sha256"] = source_sha256
            prepare_manifest.append(entry)

    if write_mode == "prepare" and old_names:
        list_file = (
            output_folder.parent / "operations" / "prepare" / folder.name
            / "old_names.txt"
        )
        try:
            list_file.parent.mkdir(parents=True, exist_ok=True)
            list_file.write_text(
                "".join(f"{name}\n" for name in old_names),
                encoding="utf-8",
            )
        except OSError as error:
            log("error", f"Could not write {list_file}: {error}")
            failed += 1

    processed = len(media_files) - skipped
    log(
        "success",
        f"Completed {folder.name}: {processed} media files processed, "
        f"{skipped} skipped, "
        f"{needing_changes} needing changes, {failed} errors",
    )
    return processed, sidecars, needing_changes, written, failed


def write_global_reports(
    output_root: Path,
    write_mode: str,
    folder_count: int,
    totals: tuple[int, int, int, int, int],
    reports: dict[str, list[str]],
) -> None:
    images, sidecars, needing_changes, written, errors = totals
    output_root.mkdir(parents=True, exist_ok=True)

    report_files = {
        "all": "all.txt",
        "changed": "changed.txt",
        "timezone_within_12h": "timezone_differences_within_12h.txt",
        "timezone_over_12h": "timezone_differences_over_12h.txt",
        "failed_to_recognize": "failed_to_recognize.txt",
        "motion_video_time_conflict": "motion_video_time_conflicts.txt",
    }
    for key, filename in report_files.items():
        paths = sorted(set(reports[key]), key=str.casefold)
        (output_root / filename).write_text(
            "".join(f"{path}\n" for path in paths), encoding="utf-8"
        )
        log("success", f"Wrote {filename}: {len(paths)} path(s)")

    meta_lines = [
        "Google Photos Takeout metadata processing summary",
        f"Source directory: {reports['source'][0] if reports['source'] else '<unknown>'}",
        f"Output directory: {output_root}",
        f"Mode: {write_mode}",
        "",
        f"Photo folders processed: {folder_count}",
        f"Media files processed: {images}",
        f"Media files with sidecar metadata: {sidecars}",
        f"Media files requiring metadata changes: {needing_changes}",
        f"Media files with metadata successfully written: {written}",
        f"Media files with processing errors: {errors}",
        f"Likely timezone differences within +/-12h: {len(set(reports['timezone_within_12h']))}",
        f"Date differences over +/-12h: {len(set(reports['timezone_over_12h']))}",
        f"Files ExifTool failed to recognize: {len(set(reports['failed_to_recognize']))}",
        f"Motion videos with a different source time than their JPEG sidecar: {len(set(reports['motion_video_time_conflict']))}",
        "Unrecognized and unsupported file types are copied in image mode; only filesystem dates are applied when photoTakenTime is available.",
        "Verified Pixel .MP Motion Photo MP4 components are copied unchanged with an .mp4 extension and processed using the companion .MP.jpg supplemental JSON when available.",
    ]
    if write_mode == "diff":
        meta_lines.extend((
            "",
            "Diff mode does not modify media files; changed.txt is therefore empty.",
            "Per-media proposed changes are stored in *.diff.txt files.",
        ))
    elif write_mode == "prepare":
        meta_lines.extend((
            "",
            "Only mislabeled media, numbered-sidecar images, GIFs needing UTC XMP, and edited images using a sibling sidecar were processed.",
            "Ready replacements are listed in manifest.jsonl; per-file operations are in <folder>/*.diff.txt.",
        ))
    (output_root / "meta.txt").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
    log("success", f"Wrote meta.txt: {output_root / 'meta.txt'}")


def find_and_process_photo_folders(
    root_dir: Path, output_root: Path, write_mode: str,
) -> tuple[int, int, int, int, int, int]:
    log("info", f"Searching for subfolders in: {root_dir}")
    photo_folders = sorted(
        (path for path in root_dir.iterdir() if path.is_dir()),
        key=lambda path: str(path).casefold(),
    )

    reports: dict[str, list[str]] = {
        "source": [str(root_dir)],
        "all": [],
        "changed": [],
        "timezone_within_12h": [],
        "timezone_over_12h": [],
        "failed_to_recognize": [],
        "motion_video_time_conflict": [],
    }
    totals = [0, 0, 0, 0, 0]
    prepare_manifest: list[dict[str, str]] = []
    log("info", f"Found {len(photo_folders)} photo folder(s)")
    for folder in photo_folders:
        relative_folder = folder.relative_to(root_dir)
        destination = output_root / relative_folder
        result = process_photo_folder(
            folder, destination, write_mode, reports, prepare_manifest
        )
        totals = [total + value for total, value in zip(totals, result)]

    report_root = (
        output_root / "operations" / "prepare"
        if write_mode == "prepare" else output_root
    )
    write_global_reports(report_root, write_mode, len(photo_folders), tuple(totals), reports)
    if write_mode == "prepare":
        manifest_path = report_root / "manifest.jsonl"
        manifest_path.write_text(
            "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in prepare_manifest),
            encoding="utf-8",
        )
        log("success", f"Wrote prepare manifest: {manifest_path}")
    return len(photo_folders), *totals


def process_folder(
    takeout_folder: Path, output_folder: Path, write_mode: str,
) -> int:
    log("info", f"Processing source folder: {takeout_folder}")
    log("info", f"Writing results to: {output_folder}")
    google_photo_dir = takeout_folder / "Google Photos"
    folders, images, sidecars, needing_changes, written, errors = find_and_process_photo_folders(
        google_photo_dir, output_folder, write_mode
    )
    log("success", "Completed processing")
    log(
        "success",
        f"Summary: {folders} photo folders, {images} media files checked, "
        f"{needing_changes} needing changes, {written} metadata writes, {errors} errors",
    )
    return 1 if errors else 0

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Compare Google Photos Takeout JSON metadata with image and video metadata. "
            "Write results to a separate output directory."
        ),
        epilog="Example: %(prog)s /path/to/Takeout /path/to/output --write diff",
    )
    parser.add_argument(
        "directory",
        help="A folder containing one or more 'Photos from *' directories",
    )
    parser.add_argument(
        "output_directory",
        help="Separate directory where reports or processed images will be written",
    )
    parser.add_argument(
        "--write",
        choices=("image", "diff", "prepare"),
        default="diff",
        help="image: process all files; diff: write reports only (default); prepare: repair mislabeled media, GIF dates, numbered sidecars, and edited images",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    target_dir = Path(args.directory).expanduser()
    output_dir = Path(args.output_directory).expanduser()

    log("info", "Google Photos Takeout Metadata Comparator")
    log("info", "===========================================")

    exiftool_path = shutil.which("exiftool")
    if exiftool_path is None:
        log("error", "exiftool is not installed. Install it with: brew install exiftool")
        return 1
    log("success", f"exiftool found at {exiftool_path}")

    if not target_dir.is_dir():
        log("error", f"Directory does not exist: {target_dir}")
        return 1

    target_dir = target_dir.resolve()
    output_dir = output_dir.resolve()
    if output_dir == target_dir or target_dir in output_dir.parents:
        log("error", "Output directory must not be the source directory or a directory inside it.")
        return 1

    log("info", f"Target directory: {target_dir}")
    log("info", f"Output directory: {output_dir}")
    exit_code = process_folder(target_dir, output_dir, args.write)

    log("success", "Script completed.")
    if args.write == "image":
        log("info", "All source files except JSON sidecars were copied to the output directory; recognized files receive supported metadata writes, while unrecognized files receive filesystem-date writes only.")
    elif args.write == "prepare":
        log("info", "Only targeted media repairs were written. Operation reports and manifest are in operations/prepare/.")
    elif args.write == "diff":
        log("info", "Only per-media diff reports for files with metadata changes were written.")
    report_directory = output_dir / "operations" / "prepare" if args.write == "prepare" else output_dir
    log("info", f"Global reports (meta.txt, all.txt, changed.txt, timezone lists, and failed_to_recognize.txt) were written to {report_directory}.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
