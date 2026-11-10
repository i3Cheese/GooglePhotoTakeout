#!/usr/bin/env python3
"""Compare Google Photos Takeout JSON metadata with image metadata.

The script looks for directories named ``Takeout*`` and, inside them,
recursively processes directories named ``Photos from *``. It does not copy or
modify photos. Instead, it writes a ``changed.txt`` report in each photo folder
containing only the metadata differences and a ready-to-run exiftool command
for each affected image.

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
    try:
        return datetime.strptime(str(value), "%Y:%m:%d %H:%M:%S")
    except ValueError:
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
    return current_instant == desired_datetime


def values_equal(tag: str, current: Any, desired: str) -> bool:
    """Compare ExifTool's current value with a value we intend to write."""
    if current is None:
        return False

    if tag in {"GPSLatitude", "GPSLongitude", "GPSAltitude"}:
        current_number = as_number(current)
        desired_number = as_number(desired)
        if current_number is None or desired_number is None:
            return False
        # GPS coordinates are stored as rationals, so allow tiny conversion
        # differences rather than reporting harmless representation changes.
        tolerance = 1e-8 if tag != "GPSAltitude" else 1e-3
        return math.isclose(current_number, desired_number, rel_tol=0.0, abs_tol=tolerance)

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


def process_photo_folder(
    folder: Path, output_folder: Path, write_mode: str, report_file: Path,
) -> tuple[int, int, int]:
    """Process one photo folder and write all generated files under output_folder.

    Returns (images_seen, images_with_changes, images_failed).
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

    changed_files: list[str] = []
    images_failed = 0
    images_with_sidecars = 0

    for image_file in image_files:
        output_image = output_folder / image_file.name
        sidecar = find_metadata_file(folder, image_file)
        changes: list[tuple[str, Any, str]] = []

        if sidecar is not None:
            images_with_sidecars += 1
            metadata = load_sidecar(sidecar)
            if metadata is None:
                images_failed += 1
                if write_mode == "image":
                    try:
                        shutil.copy2(image_file, output_image)
                    except OSError as error:
                        log("error", f"Could not copy {image_file}: {error}")
                        images_failed += 1
                continue

            desired = build_desired_metadata(metadata, image_file.name)
            if desired:
                current = read_image_metadata(image_file)
                if current is None:
                    images_failed += 1
                    if write_mode == "image":
                        try:
                            shutil.copy2(image_file, output_image)
                        except OSError as error:
                            log("error", f"Could not copy {image_file}: {error}")
                            images_failed += 1
                    continue

                date_pairs = {
                    "CreateDate": "OffsetTimeDigitized",
                    "DateTimeOriginal": "OffsetTimeOriginal",
                }
                unknown_date_pairs: set[str] = set()

                for tag, desired_value in desired.items():
                    current_value = current.get(tag)

                    if tag in date_pairs:
                        offset_tag = date_pairs[tag]
                        comparison = date_instant_equal(
                            current_value, current.get(offset_tag), desired_value
                        )
                        if comparison is None:
                            unknown_date_pairs.add(tag)
                            continue
                        if comparison:
                            # Same instant: preserve the existing wall time and offset.
                            continue
                        changes.append((tag, current_value, desired_value))
                        current_offset = current.get(offset_tag)
                        if not values_equal(offset_tag, current_offset, "+00:00"):
                            changes.append((offset_tag, current_offset, "+00:00"))
                        continue

                    if tag in date_pairs.values():
                        # Offset tags are handled together with their date tags.
                        continue

                    if not values_equal(tag, current_value, desired_value):
                        changes.append((tag, current_value, desired_value))

                for tag in sorted(unknown_date_pairs):
                    log(
                        "warning",
                        f"Cannot safely compare {tag} for {image_file.name}: "
                        f"the existing EXIF timestamp has no valid timezone offset; "
                        "leaving it unchanged.",
                    )

        if changes:
            changed_files.append(image_file.name)
            log("warning", f"Found {len(changes)} changed tag(s): {image_file.name}")

        if write_mode == "image":
            try:
                shutil.copy2(image_file, output_image)
            except OSError as error:
                log("error", f"Could not copy {image_file} to {output_image}: {error}")
                images_failed += 1
                continue
            if changes and not apply_metadata(output_image, changes):
                images_failed += 1
            elif changes:
                log("success", f"Wrote updated image: {output_image}")
        elif changes:
            diff_file = output_folder / f"{image_file.name}.diff.txt"
            section = [
                f"Image: {image_file}",
                f"JSON:  {sidecar}",
                "",
                "Changes:",
            ]
            for tag, current_value, desired_value in changes:
                section.extend((
                    f"  {tag}",
                    f"    Current file value: {display_value(current_value)}",
                    f"    JSON-derived value: {display_value(desired_value)}",
                ))
            section.extend((
                "",
                "Command to apply these changes:",
                f"  {make_exiftool_command(image_file, changes)}",
                "",
            ))
            try:
                diff_file.write_text("\n".join(section), encoding="utf-8")
                log("success", f"Wrote diff: {diff_file}")
            except OSError as error:
                log("error", f"Could not write diff report {diff_file}: {error}")
                images_failed += 1

    # changed.txt is an index of images that have a corresponding per-image diff.
    index_lines = [
        "================================="
        "Google Photos Takeout metadata changes",
        f"Source folder: {folder}",
        f"Output folder: {output_folder}",
        f"Mode: {write_mode}",
        "",
        ("Images were copied to the output folder; changed metadata was applied to copies."
         if write_mode == "image" else
         "No images were modified; per-image details and exiftool commands are in *.diff.txt."),
        "",
        f"Images checked: {len(image_files)}",
        f"Images with sidecar metadata: {images_with_sidecars}",
        f"Images that would change: {len(changed_files)}",
        f"Images with processing errors: {images_failed}",
        "",
        "Changed files:",
    ]
    if changed_files:
        if write_mode == "diff":
            index_lines.extend(f"  {name}  ->  {name}.diff.txt" for name in changed_files)
        else:
            index_lines.extend(f"  {name}  (metadata updated in output copy)" for name in changed_files)
    else:
        index_lines.append("  (none)")
    index_lines.append("=================================")
    index_lines.append("")

    try:
        with report_file.open("a", encoding="utf-8") as f:
            f.write("\n".join(index_lines))
    except OSError as error:
        log("error", f"Could not write report {report_file}: {error}")
        images_failed += 1
    else:
        log("success", f"Wrote index: {report_file}")

    log(
        "success",
        f"Completed {folder.name}: {len(image_files)} images checked, "
        f"{len(changed_files)} with metadata differences, {images_failed} errors",
    )
    return len(image_files), len(changed_files), images_failed

def find_and_process_photo_folders(
    root_dir: Path, output_root: Path, write_mode: str
) -> tuple[int, int, int, int]:
    log("info", f"Searching for subfolders in: {root_dir}")
    photo_folders = sorted(
        (path for path in root_dir.iterdir() if path.is_dir()),
        key=lambda path: str(path).casefold(),
    )

    if not photo_folders:
        log("warning", f"No subfolders found in: {root_dir}")
        return 0, 0, 0, 0

    log("info", f"Found {len(photo_folders)} photo folder(s)")
    totals = [0, 0, 0]
    report_file = output_root / "changed.txt"
    for folder in photo_folders:
        relative_folder = folder.relative_to(root_dir)
        destination = output_root / relative_folder
        result = process_photo_folder(folder, destination, write_mode, report_file)
        totals = [total + value for total, value in zip(totals, result)]

    return len(photo_folders), *totals


def process_folder(takeout_folder: Path, output_folder: Path, write_mode: str) -> int:
    log("info", f"Processing source folder: {takeout_folder}")
    log("info", f"Writing results to: {output_folder}")
    folders, images, changed, errors = find_and_process_photo_folders(
        takeout_folder, output_folder, write_mode
    )
    log("success", "Completed processing")
    log(
        "success",
        f"Summary: {folders} photo folders, {images} images checked, "
        f"{changed} images with metadata differences, {errors} errors",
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
    log("info", "A changed.txt index was written for every processed photo folder.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
