#!/usr/bin/env python3
"""Copy Google Photos Takeout images and embed their JSON metadata with exiftool.

The script looks for top-level directories named ``Takeout*``. Within each one,
  it recursively finds directories named ``Photos from *`` and creates a sibling
output directory with `` output`` appended to its name.

Only Python's standard library and ``exiftool`` are required; ``jq`` is not.
"""

from __future__ import annotations

import argparse
import json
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
    ".tiff",
    ".bmp",
    ".gif",
}

# Use colors only when writing to an interactive terminal.
USE_COLOR = sys.stdout.isatty()
COLORS = {
    "red": "\033[0;31m",
    "green": "\033[0;32m",
    "yellow": "\033[1;33m",
    "blue": "\033[0;34m",
    "reset": "\033[0m",
}


def log(level: str, message: str) -> None:
    labels = {"info": "INFO", "success": "SUCCESS", "warning": "WARNING", "error": "ERROR"}
    color = {"info": "blue", "success": "green", "warning": "yellow", "error": "red"}[level]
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
    """Match jq's `// empty` behavior for null/missing/empty-string values."""
    return value is not None and value != ""


def exif_date(timestamp: Any) -> str | None:
    """Format a Unix timestamp in local time, like `date -r ...` on macOS."""
    if not has_value(timestamp):
        return None
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%Y:%m:%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def exif_value(value: Any) -> str:
    """Convert a JSON scalar to the string expected by exiftool."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def convert_metadata_to_exif(json_file: Path, image_file: Path) -> bool:
    """Read a Takeout sidecar and apply its available metadata to an image."""
    try:
        with json_file.open("r", encoding="utf-8") as file:
            metadata = json.load(file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        log("warning", f"Could not read metadata file {json_file.name}: {error}")
        return False

    if not isinstance(metadata, dict):
        log("warning", f"Metadata file does not contain a JSON object: {json_file.name}")
        return False

    args: list[str] = []

    title = metadata.get("title")
    if has_value(title):
        args.append(f"-Title={exif_value(title)}")

    description = metadata.get("description")
    if has_value(description):
        args.append(f"-Description={exif_value(description)}")

    creation_date = exif_date(get_nested(metadata, "creationTime", "timestamp"))
    if creation_date:
        args.extend((f"-CreateDate={creation_date}", f"-DateTimeOriginal={creation_date}"))

    photo_taken_date = exif_date(get_nested(metadata, "photoTakenTime", "timestamp"))
    if photo_taken_date:
        # Keep the original script's precedence: photoTakenTime is applied after
        # creationTime and therefore takes precedence for DateTimeOriginal.
        args.append(f"-DateTimeOriginal={photo_taken_date}")

    latitude = get_nested(metadata, "geoData", "latitude")
    longitude = get_nested(metadata, "geoData", "longitude")
    altitude = get_nested(metadata, "geoData", "altitude")

    if has_value(latitude) and has_value(longitude):
        try:
            lat_number = float(latitude)
            lon_number = float(longitude)
        except (TypeError, ValueError):
            lat_number = lon_number = 0.0

        # Takeout commonly uses 0/0 as an empty location.
        if lat_number != 0.0 and lon_number != 0.0:
            args.extend((f"-GPSLatitude={exif_value(latitude)}", f"-GPSLongitude={exif_value(longitude)}"))
            if has_value(altitude) and str(altitude) not in {"0", "0.0"}:
                args.append(f"-GPSAltitude={exif_value(altitude)}")

    # Store all Google Photos-specific values in one UserComment. Supplying
    # -UserComment several times would cause later values to replace earlier ones.
    user_comment_parts: list[str] = []
    image_views = metadata.get("imageViews")
    if has_value(image_views):
        user_comment_parts.append(f"Google Photos Views: {exif_value(image_views)}")

    url = metadata.get("url")
    if has_value(url):
        user_comment_parts.append(f"Google Photos URL: {exif_value(url)}")

    device_type = get_nested(metadata, "googlePhotosOrigin", "mobileUpload", "deviceType")
    if has_value(device_type):
        user_comment_parts.append(f"Device Type: {exif_value(device_type)}")

    if user_comment_parts:
        args.append(f"-UserComment={' | '.join(user_comment_parts)}")

    if not args:
        return False

    try:
        result = subprocess.run(
            ["exiftool", "-overwrite_original", *args, str(image_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError as error:
        log("error", f"Could not run exiftool: {error}")
        return False

    return result.returncode == 0


def find_metadata_file(folder: Path, image_file: Path) -> Path | None:
    """Find a sidecar using the same four filename patterns as the shell script."""
    image_name = image_file.name
    image_base = image_file.stem
    candidates = (
        folder / f"{image_base}.suppl.json",
        folder / f"{image_base}.supplemental-metadata.json",
        folder / f"{image_name}.suppl.json",
        folder / f"{image_name}.supplemental-metadata.json",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def process_photo_folder(folder: Path) -> None:
    folder_name = folder.name
    output_folder = folder.parent / f"{folder_name} output"

    log("info", f"Processing folder: {folder}")
    output_folder.mkdir(parents=True, exist_ok=True)
    log("info", f"Created output folder: {output_folder}")

    image_files = sorted(
        (path for path in folder.iterdir() if path.is_file() and not path.is_symlink()
         and path.suffix.lower() in IMAGE_EXTENSIONS),
        key=lambda path: path.name.casefold(),
    )

    processed_count = 0
    metadata_attached_count = 0

    for image_file in image_files:
        image_name = image_file.name
        metadata_file = find_metadata_file(folder, image_file)
        output_image = output_folder / image_name

        try:
            shutil.copy2(image_file, output_image)
        except OSError as error:
            log("error", f"Could not copy {image_name}: {error}")
            continue

        if metadata_file is not None:
            log("info", f"Processing: {image_name} with metadata: {metadata_file.name}")
            if convert_metadata_to_exif(metadata_file, output_image):
                log("success", f"Successfully attached metadata to: {image_name}")
                metadata_attached_count += 1
            else:
                log("warning", f"Could not attach metadata to: {image_name} (metadata file available: {metadata_file.name})")
        else:
            log("info", f"Copied image without metadata: {image_name}")

        processed_count += 1

    log(
        "success",
        f"Completed processing {folder_name}: {processed_count} images processed, "
        f"{metadata_attached_count} with metadata attached",
    )


def find_and_process_photo_folders(root_dir: Path) -> None:
    log("info", f"Searching for 'Photos from *' folders in: {root_dir}")
    photo_folders = sorted(
        (path for path in root_dir.rglob("Photos from *") if path.is_dir()),
        key=lambda path: str(path).casefold(),
    )

    if not photo_folders:
        log("warning", f"No 'Photos from *' folders found in: {root_dir}")
        return

    log("info", f"Found {len(photo_folders)} photo folder(s) to process")
    for folder in photo_folders:
        process_photo_folder(folder)

    log("success", f"Completed processing all photo folders in: {root_dir}")


def process_all_takeouts(current_dir: Path) -> None:
    log("info", f"Processing all takeout folders in: {current_dir}")
    takeout_folders = sorted(
        (path for path in current_dir.glob("Takeout*") if path.is_dir()),
        key=lambda path: path.name.casefold(),
    )

    if not takeout_folders:
        log("warning", f"No takeout folders found in: {current_dir}")
        return

    log("info", f"Found {len(takeout_folders)} takeout folder(s)")
    for takeout_folder in takeout_folders:
        log("info", f"Processing takeout folder: {takeout_folder.name}")
        find_and_process_photo_folders(takeout_folder)

    log("success", "Completed processing all takeout folders")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Process Google Photos Takeout folders and copy images into sibling "
            "directories named '<photo-folder> output', embedding metadata with exiftool."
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

    log("info", "Google Photos Takeout Metadata Processor (Advanced)")
    log("info", "==================================================")

    exiftool_path = shutil.which("exiftool")
    if exiftool_path is None:
        log("error", "exiftool is not installed. Install it with: brew install exiftool")
        return 1
    log("success", f"exiftool found at {exiftool_path}")

    if not target_dir.is_dir():
        log("error", f"Directory does not exist: {target_dir}")
        return 1

    target_dir = target_dir.resolve()
    log("info", f"Target directory: {target_dir}")

    process_all_takeouts(target_dir)

    log("success", "Script completed successfully!")
    log("info", "Check the sibling 'Photos from * output' folders for processed images.")
    log("info", "Images with successfully attached metadata will have EXIF data embedded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
