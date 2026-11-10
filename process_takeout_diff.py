#!/usr/bin/env python3
"""Compare Google Photos Takeout JSON metadata with image metadata.

The script looks for directories named ``Takeout*`` and, inside them,
recursively processes directories named ``Photos from *``. It does not copy or
modify photos. Instead, it writes a ``changed.txt`` report in each photo folder
containing only the metadata differences and a ready-to-run exiftool command
for each affected image.

Requirements: Python 3.10+ and exiftool. No jq or third-party Python packages.
"""

from __future__ import annotations

import argparse
import json
import math
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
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
    "GPSLatitude",
    "GPSLongitude",
    "GPSAltitude",
    "UserComment",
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
    """Format a Unix timestamp in local time, as the previous shell script did."""
    if not has_value(timestamp):
        return None
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%Y:%m:%d %H:%M:%S")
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


def build_desired_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    """Build the tag values the Takeout JSON would write to the image."""
    desired: dict[str, str] = {}

    title = metadata.get("title")
    if has_value(title):
        desired["Title"] = exif_value(title)

    description = metadata.get("description")
    if has_value(description):
        desired["Description"] = exif_value(description)

    creation_date = exif_date(get_nested(metadata, "creationTime", "timestamp"))
    if creation_date:
        desired["CreateDate"] = creation_date
        desired["DateTimeOriginal"] = creation_date

    photo_taken_date = exif_date(get_nested(metadata, "photoTakenTime", "timestamp"))
    if photo_taken_date:
        # Preserve the previous script's precedence: photoTakenTime wins for
        # DateTimeOriginal when both timestamps are present.
        desired["DateTimeOriginal"] = photo_taken_date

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

    # Compose the Google Photos information into one comment. Multiple
    # -UserComment arguments would overwrite one another in ExifTool.
    comment_parts: list[str] = []

    image_views = metadata.get("imageViews")
    if has_value(image_views):
        comment_parts.append(f"Google Photos Views: {exif_value(image_views)}")

    url = metadata.get("url")
    if has_value(url):
        comment_parts.append(f"Google Photos URL: {exif_value(url)}")

    device_type = get_nested(metadata, "googlePhotosOrigin", "mobileUpload", "deviceType")
    if has_value(device_type):
        comment_parts.append(f"Device Type: {exif_value(device_type)}")

    if comment_parts:
        desired["UserComment"] = " | ".join(comment_parts)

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


def process_photo_folder(folder: Path) -> tuple[int, int, int]:
    """Compare every image in a folder and write its changed.txt report.

    Returns (images_seen, images_with_changes, images_failed).
    """
    log("info", f"Comparing metadata in: {folder}")
    image_files = sorted(
        (
            path for path in folder.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in IMAGE_EXTENSIONS
        ),
        key=lambda path: path.name.casefold(),
    )

    report_sections: list[str] = [
        "Google Photos Takeout metadata change report",
        f"Folder: {folder}",
        "",
        "This is a dry run. No image files were copied or modified.",
        "Run a listed exiftool command manually to apply that image's changes.",
        "",
    ]

    images_with_changes = 0
    images_failed = 0
    images_with_sidecars = 0

    for image_file in image_files:
        sidecar = find_metadata_file(folder, image_file)
        if sidecar is None:
            continue

        images_with_sidecars += 1
        metadata = load_sidecar(sidecar)
        if metadata is None:
            images_failed += 1
            continue

        desired = build_desired_metadata(metadata)
        if not desired:
            log("info", f"No usable metadata in {sidecar.name}")
            continue

        current = read_image_metadata(image_file)
        if current is None:
            images_failed += 1
            continue

        changes: list[tuple[str, Any, str]] = []
        for tag, desired_value in desired.items():
            current_value = current.get(tag)
            if not values_equal(tag, current_value, desired_value):
                changes.append((tag, current_value, desired_value))

        if not changes:
            log("info", f"No changes: {image_file.name}")
            continue

        images_with_changes += 1
        log("warning", f"Would change {len(changes)} tag(s): {image_file.name}")

        section = [
            "=" * 88,
            f"Image: {image_file}",
            f"JSON:  {sidecar}",
            "",
            "Changes:",
        ]
        for tag, current_value, desired_value in changes:
            section.extend(
                (
                    f"  {tag}",
                    f"    Current file value: {display_value(current_value)}",
                    f"    JSON-derived value: {display_value(desired_value)}",
                )
            )
        section.extend(
            (
                "",
                "Command to apply these changes:",
                f"  {make_exiftool_command(image_file, changes)}",
                "",
            )
        )
        report_sections.extend(section)

    if images_with_changes == 0:
        report_sections.append("No metadata changes found.")

    report_sections.extend(
        (
            "",
            "Summary:",
            f"  Images in folder: {len(image_files)}",
            f"  Images with sidecar metadata: {images_with_sidecars}",
            f"  Images that would change: {images_with_changes}",
            f"  Images with processing errors: {images_failed}",
            "",
        )
    )

    report_file = folder / "changed.txt"
    try:
        report_file.write_text("\n".join(report_sections), encoding="utf-8")
    except OSError as error:
        log("error", f"Could not write report {report_file}: {error}")
        images_failed += 1
    else:
        log("success", f"Wrote report: {report_file}")

    log(
        "success",
        f"Completed {folder.name}: {len(image_files)} images checked, "
        f"{images_with_changes} would change, {images_failed} errors",
    )
    return len(image_files), images_with_changes, images_failed


def find_and_process_photo_folders(root_dir: Path) -> tuple[int, int, int, int]:
    log("info", f"Searching for 'Photos from *' folders in: {root_dir}")
    photo_folders = sorted(
        (path for path in root_dir.rglob("Photos from *") if path.is_dir()),
        key=lambda path: str(path).casefold(),
    )

    if not photo_folders:
        log("warning", f"No 'Photos from *' folders found in: {root_dir}")
        return 0, 0, 0, 0

    log("info", f"Found {len(photo_folders)} photo folder(s)")
    totals = [0, 0, 0]
    for folder in photo_folders:
        result = process_photo_folder(folder)
        totals = [total + value for total, value in zip(totals, result)]

    return len(photo_folders), *totals


def process_folder(takeout_folder: Path) -> int:
    log("info", f"Processing folder in: {takeout_folder}")
    totals = find_and_process_photo_folders(takeout_folder)
    folders, images, changed, errors = totals
    log("success", "Completed processing")
    log(
        "success",
        f"Summary: {folders} photo folders, {images} images checked, "
        f"{changed} images would change, {errors} errors",
    )
    return 1 if errors else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Compare Google Photos Takeout JSON metadata with image metadata. "
            "Write per-folder changed.txt reports without modifying photos."
        ),
        epilog="Example: %(prog)s /path/to/takeouts",
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Directory containing Takeout folders (default: current directory)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    target_dir = Path(args.directory).expanduser()

    log("info", "Google Photos Takeout Metadata Comparator")
    log("info", "===========================================")

    exiftool_path = shutil.which("exiftool")
    if exiftool_path is None:
        log("error", "exiftool is not installed. Install it with: brew install exiftool")
        return 0
    log("success", f"exiftool found at {exiftool_path}")

    if not target_dir.is_dir():
        log("error", f"Directory does not exist: {target_dir}")
        return 0

    target_dir = target_dir.resolve()
    log("info", f"Target directory: {target_dir}")
    exit_code = process_folder(target_dir)

    log("success", "Script completed. No image files were modified.")
    log("info", "Review each 'Photos from *' folder's changed.txt before running commands.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
