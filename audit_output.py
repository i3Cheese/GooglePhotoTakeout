#!/usr/bin/env python3
"""Audit file formats and capture timestamps in a processed Takeout directory."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from process_takeout_metadata import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS


TAG_ARGS = (
    "-FileType", "-FileTypeExtension", "-MIMEType",
    "-DateTimeOriginal", "-CreateDate",
    "-OffsetTimeOriginal", "-OffsetTimeDigitized",
    "-QuickTime:CreateDate", "-QuickTime:TrackCreateDate",
    "-QuickTime:MediaCreateDate", "-XMP:CreateDate", "-XMP:DateTimeOriginal",
    "-FileModifyDate", "-FileCreateDate",
)

EXTENSION_GROUPS = (
    {"jpg", "jpeg", "jpe"}, {"tif", "tiff"}, {"heic", "heif"},
    {"mp4", "m4v"}, {"mov", "qt"}, {"mpg", "mpeg"},
    {"3gp", "3g2"}, {"nef", "nrw"}, {"json", "jsonl"},
)


def type_matches(suffix: str, detected: str) -> bool:
    suffix = suffix.lower().lstrip(".")
    detected = detected.lower().lstrip(".")
    return suffix == detected or any(
        suffix in group and detected in group for group in EXTENSION_GROUPS
    )


def parse_date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) >= 10 and value[4] == ":" and value[7] == ":":
        value = value[:4] + "-" + value[5:7] + "-" + value[8:]
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(value.replace(" ", "T", 1))
    except ValueError:
        return None


def with_exif_offset(date: datetime, offset: object) -> datetime:
    if date.tzinfo is not None or not isinstance(offset, str):
        return date
    if not re.fullmatch(r"[+-]\d\d:\d\d", offset):
        return date
    hours, minutes = int(offset[1:3]), int(offset[4:6])
    if hours > 23 or minutes > 59:
        return date
    delta = timedelta(hours=hours, minutes=minutes)
    if offset[0] == "-":
        delta = -delta
    return date.replace(tzinfo=timezone(delta))


def capture_date(data: dict[str, object], is_image: bool) -> datetime | None:
    if is_image:
        candidates = (
            ("EXIF:DateTimeOriginal", "EXIF:OffsetTimeOriginal"),
            ("XMP:DateTimeOriginal", None),
            ("EXIF:CreateDate", "EXIF:OffsetTimeDigitized"),
            ("XMP:CreateDate", None),
            ("QuickTime:CreateDate", None),
        )
    else:
        candidates = (
            ("XMP:CreateDate", None),
            ("QuickTime:CreateDate", None),
            ("EXIF:DateTimeOriginal", "EXIF:OffsetTimeOriginal"),
        )
    for tag, offset_tag in candidates:
        date = parse_date(data.get(tag))
        if date is not None:
            return with_exif_offset(date, data.get(offset_tag)) if offset_tag else date
    return None


def inspect(path: Path, data: dict[str, object]) -> list[str]:
    problems: list[str] = []
    mime = data.get("File:MIMEType")
    is_image = path.suffix.lower() in IMAGE_EXTENSIONS or (
        isinstance(mime, str) and mime.startswith("image/")
    )
    is_video = path.suffix.lower() in VIDEO_EXTENSIONS or (
        isinstance(mime, str) and mime.startswith("video/")
    )
    detected = data.get("File:FileTypeExtension")
    if not isinstance(detected, str) or not detected:
        if is_image or is_video:
            problems.append("UNRECOGNIZED_TYPE: ExifTool could not identify the file format")
    elif not path.suffix:
        problems.append(f"MISSING_EXTENSION: detected .{detected.lower()}")
    elif not type_matches(path.suffix, detected):
        problems.append(
            f"TYPE_MISMATCH: extension {path.suffix.lower()}, detected .{detected.lower()}"
        )

    modified = parse_date(data.get("File:FileModifyDate"))
    if modified is None or modified.tzinfo is None:
        problems.append("MISSING_FILE_TIME: no valid FileModifyDate")

    if not (is_image or is_video):
        return problems

    if is_image and detected and str(detected).lower() in {"jpg", "jpeg", "png", "webp"}:
        if not any(data.get(tag) for tag in (
            "EXIF:DateTimeOriginal", "XMP:DateTimeOriginal"
        )):
            problems.append("MISSING_METADATA: no DateTimeOriginal")
        if not any(data.get(tag) for tag in (
            "EXIF:CreateDate", "XMP:CreateDate"
        )):
            problems.append("MISSING_METADATA: no CreateDate")

    captured = capture_date(data, is_image)
    if captured is None:
        problems.append("MISSING_METADATA: no valid capture date")
        return problems
    if captured.tzinfo is None:
        problems.append("MISSING_TIMEZONE: capture date has no usable UTC offset")
        return problems

    if is_image:
        other = parse_date(data.get("EXIF:CreateDate"))
        if other is not None:
            other = with_exif_offset(other, data.get("EXIF:OffsetTimeDigitized"))
            if other.tzinfo is not None and abs((other - captured).total_seconds()) > 2:
                problems.append("EMBEDDED_TIME_MISMATCH: CreateDate differs from capture date")
    else:
        for tag in (
            "QuickTime:CreateDate", "QuickTime:TrackCreateDate",
            "QuickTime:MediaCreateDate",
        ):
            other = parse_date(data.get(tag))
            if other is not None and other.tzinfo is not None:
                if abs((other - captured).total_seconds()) > 2:
                    problems.append(f"EMBEDDED_TIME_MISMATCH: {tag} differs from capture date")

    if modified is not None and modified.tzinfo is not None:
        if abs((modified - captured).total_seconds()) > 2:
            problems.append("TIME_MISMATCH: FileModifyDate differs from capture date")

    created = parse_date(data.get("File:FileCreateDate"))
    if created is None or created.tzinfo is None:
        problems.append("MISSING_FILE_TIME: no valid FileCreateDate")
    elif abs((created - captured).total_seconds()) > 2:
        problems.append("TIME_MISMATCH: FileCreateDate differs from capture date")
    return problems


def read_batch(paths: list[Path]) -> tuple[dict[Path, dict[str, object]], str]:
    command = [
        "exiftool", "-j", "-G0", "-s", "-n", "-api", "QuickTimeUTC=1",
        *TAG_ARGS, "--", *(str(path) for path in paths),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        rows = []
    found: dict[Path, dict[str, object]] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("SourceFile"), str):
                found[Path(row["SourceFile"]).resolve()] = row
    messages = [
        line.strip() for line in result.stderr.splitlines()
        if "Warning:" in line or "Error:" in line
    ]
    if result.returncode != 0 and not messages and len(found) != len(paths):
        messages.append(f"ExifTool exited with status {result.returncode}")
    return found, "\n".join(messages)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="Processed output directory to check recursively")
    args = parser.parse_args()
    root = Path(args.directory).expanduser().resolve()
    if not root.is_dir():
        parser.error(f"Not a directory: {root}")
    if shutil.which("exiftool") is None:
        parser.error("exiftool is required")

    files: list[Path] = []
    bad: dict[Path, list[str]] = {}
    def walk_error(error: OSError) -> None:
        if error.filename:
            bad[Path(error.filename)] = [f"READ_ERROR: cannot list directory: {error}"]
        else:
            print(f"READ_ERROR: cannot list directory: {error}", file=sys.stderr)

    for current, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
        dirs.sort(key=str.casefold)
        names.sort(key=str.casefold)
        for name in list(dirs):
            directory = Path(current) / name
            if directory.is_symlink():
                bad[directory] = ["SYMLINK: directory was not followed"]
                dirs.remove(name)
        for name in names:
            path = Path(current) / name
            if path.is_symlink():
                bad[path] = ["SYMLINK: file was not followed"]
            elif path.is_file():
                files.append(path)

    print(f"Checking {len(files)} file(s) under {root}", file=sys.stderr)
    for start in range(0, len(files), 100):
        batch = files[start:start + 100]
        try:
            found, error = read_batch(batch)
        except OSError as exc:
            found, error = {}, str(exc)
        if error:
            print(f"ExifTool batch {start // 100 + 1}: {error}", file=sys.stderr)
        for path in batch:
            data = found.get(path.resolve())
            if data is None:
                bad[path] = ["READ_ERROR: ExifTool returned no metadata"]
            else:
                problems = inspect(path, data)
                if problems:
                    bad[path] = problems

    for path in sorted(bad, key=lambda item: str(item.relative_to(root)).casefold()):
        relative = path.relative_to(root).as_posix()
        print(relative)
        for problem in bad[path]:
            print(f"{relative}: {problem}", file=sys.stderr)
    print(f"Checked {len(files)} file(s); {len(bad)} problematic path(s)", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
