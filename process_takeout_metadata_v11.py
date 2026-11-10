#!/usr/bin/env python3
"""Compare Google Photos Takeout JSON metadata with image metadata.

The script processes immediate subfolders of the supplied directory. It writes
per-image diff reports (in diff mode) and global summary/path lists in the
output directory.

Requirements: Python 3.10+ and exiftool.
"""

from __future__ import annotations

import argparse
import json
import math
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
}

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

    return data[0]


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

    if tag in {"GPSLatitude", "GPSLongitude", "GPSAltitude"}:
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


def find_metadata_file(folder: Path, image_file: Path) -> Path | None:
    """Find a sidecar using the four filename patterns from the shell script."""
    image_name = image_file.name
    image_base = image_file.stem
    candidates = (
        folder / f"{image_base}.suppl.json",
        folder / f"{image_base}.supplemental-metadata.json",
        folder / f"{image_name}.suppl.json",
        folder / f"{image_name}.supplemental-metadata.json",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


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
    """Apply metadata changes to an output image using ExifTool."""
    command = ["exiftool", "-overwrite_original"]
    command.extend(f"-{tag}={desired}" for tag, _current, desired in changes)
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
    return True


def copy_image(source: Path, destination: Path) -> bool:
    """Copy an image, logging any filesystem error."""
    try:
        shutil.copy2(source, destination)
    except OSError as error:
        log("error", f"Could not copy {source} to {destination}: {error}")
        return False
    return True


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
    sidecar: Path,
    output_folder: Path,
    changes: list[tuple[str, Any, str]],
) -> bool:
    """Write a per-image report containing the proposed metadata changes."""
    diff_file = output_folder / f"{image_file.name}.diff.txt"
    lines = [
        f"Image: {image_file}",
        f"JSON:  {sidecar}",
        "",
        "Changes:",
    ]

    for tag, current_value, desired_value in changes:
        lines.extend((
            f"  {tag}",
            f"    Current file value: {display_value(current_value)}",
            f"    JSON-derived value: {display_value(desired_value)}",
        ))

    lines.extend((
        "",
        "Command to apply these changes:",
        f"  {make_exiftool_command(image_file, changes)}",
        "",
    ))

    try:
        diff_file.write_text("\n".join(lines), encoding="utf-8")
    except OSError as error:
        log("error", f"Could not write diff report {diff_file}: {error}")
        return False

    log("success", f"Wrote diff: {diff_file}")
    return True


def process_image(
    image_file: Path,
    output_folder: Path,
    write_mode: str,
    reports: dict[str, list[str]],
) -> tuple[bool, bool, bool, bool]:
    """Process one image; return sidecar, changed, written, and failed flags."""
    image_path = str(image_file.resolve())
    output_image = output_folder / image_file.name
    reports["all"].append(image_path)

    sidecar = find_metadata_file(image_file.parent, image_file)
    if sidecar is None:
        failed = write_mode == "image" and not copy_image(image_file, output_image)
        return False, False, False, failed

    metadata = load_sidecar(sidecar)
    if metadata is None:
        if write_mode == "image":
            copy_image(image_file, output_image)
        return True, False, False, True

    desired = build_desired_metadata(metadata, image_file.name)
    current = read_image_metadata(image_file) if desired else {}
    if desired and current is None:
        if write_mode == "image":
            copy_image(image_file, output_image)
        return True, False, False, True

    changes, timezone_category = compare_metadata(image_file, desired, current or {})
    if timezone_category:
        reports[timezone_category].append(image_path)

    if changes:
        reports["changed"].append(str(output_image.resolve()))
        log("warning", f"Found {len(changes)} changed tag(s): {image_file.name}")

    if write_mode == "image":
        if not copy_image(image_file, output_image):
            return True, bool(changes), False, True
        if not changes:
            return True, False, False, False
        if not apply_metadata(output_image, changes):
            return True, True, False, True
        log("success", f"Wrote updated image: {output_image}")
        return True, True, True, False

    if changes and not write_diff_report(image_file, sidecar, output_folder, changes):
        return True, True, False, True

    return True, bool(changes), False, False


def process_photo_folder(
    folder: Path, output_folder: Path, write_mode: str, reports: dict[str, list[str]],
) -> tuple[int, int, int, int, int]:
    """Process one photo folder.

    Returns (images_seen, images_with_sidecars, images_needing_changes,
    images_metadata_written, images_failed).
    """
    log("info", f"Comparing metadata in: {folder}")
    output_folder.mkdir(parents=True, exist_ok=True)
    image_files = sorted(
        (
            path for path in folder.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in IMAGE_EXTENSIONS
        ),
        key=lambda path: path.name.casefold(),
    )

    sidecars = 0
    needing_changes = 0
    written = 0
    failed = 0

    for image_file in image_files:
        has_sidecar, changed, was_written, had_error = process_image(
            image_file, output_folder, write_mode, reports
        )
        sidecars += has_sidecar
        needing_changes += changed
        written += was_written
        failed += had_error

    log(
        "success",
        f"Completed {folder.name}: {len(image_files)} images checked, "
        f"{needing_changes} needing changes, {failed} errors",
    )
    return len(image_files), sidecars, needing_changes, written, failed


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
        f"Image files processed: {images}",
        f"Images with sidecar metadata: {sidecars}",
        f"Images requiring metadata changes: {needing_changes}",
        f"Images with metadata successfully written: {written}",
        f"Images with processing errors: {errors}",
        f"Likely timezone differences within +/-12h: {len(set(reports['timezone_within_12h']))}",
        f"Date differences over +/-12h: {len(set(reports['timezone_over_12h']))}",
    ]
    if write_mode == "diff":
        meta_lines.extend((
            "",
            "Diff mode does not modify image files; changed.txt is therefore empty.",
            "Per-image proposed changes are stored in *.diff.txt files.",
        ))
    (output_root / "meta.txt").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
    log("success", f"Wrote meta.txt: {output_root / 'meta.txt'}")


def find_and_process_photo_folders(
    root_dir: Path, output_root: Path, write_mode: str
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
    }
    totals = [0, 0, 0, 0, 0]
    log("info", f"Found {len(photo_folders)} photo folder(s)")
    for folder in photo_folders:
        relative_folder = folder.relative_to(root_dir)
        destination = output_root / relative_folder
        result = process_photo_folder(folder, destination, write_mode, reports)
        totals = [total + value for total, value in zip(totals, result)]

    write_global_reports(output_root, write_mode, len(photo_folders), tuple(totals), reports)
    return len(photo_folders), *totals


def process_folder(takeout_folder: Path, output_folder: Path, write_mode: str) -> int:
    log("info", f"Processing source folder: {takeout_folder}")
    log("info", f"Writing results to: {output_folder}")
    google_photo_dir = takeout_folder / "Google Photos"
    folders, images, sidecars, needing_changes, written, errors = find_and_process_photo_folders(
        google_photo_dir, output_folder, write_mode
    )
    log("success", "Completed processing")
    log(
        "success",
        f"Summary: {folders} photo folders, {images} images checked, "
        f"{needing_changes} needing changes, {written} metadata writes, {errors} errors",
    )
    return 1 if errors else 0

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Compare Google Photos Takeout JSON metadata with image metadata. "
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
        choices=("image", "diff"),
        default="diff",
        help="Write every source image with metadata applied, or write per-image .diff.txt files only when changes exist (default: diff)",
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
        log("info", "All source images were copied to the output directory; metadata changes were applied to copies.")
    else:
        log("info", "Only per-image diff reports for files with metadata changes were written.")
    log("info", "Global reports (meta.txt, all.txt, changed.txt, and timezone lists) were written to the output directory.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
