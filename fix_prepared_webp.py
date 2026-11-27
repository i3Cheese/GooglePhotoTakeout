#!/usr/bin/env python3
"""Replace media files with corrected versions produced by --write prepare."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def is_webp(path: Path) -> bool:
    with path.open("rb") as file:
        header = file.read(12)
    return header[:4] == b"RIFF" and header[8:12] == b"WEBP"


def is_jpeg(path: Path) -> bool:
    with path.open("rb") as file:
        return file.read(3) == b"\xff\xd8\xff"


def is_png(path: Path) -> bool:
    with path.open("rb") as file:
        return file.read(8) == b"\x89PNG\r\n\x1a\n"


def is_gif(path: Path) -> bool:
    with path.open("rb") as file:
        return file.read(6) in {b"GIF87a", b"GIF89a"}


def is_mp4(path: Path) -> bool:
    with path.open("rb") as file:
        header = file.read(12)
    return header[4:8] == b"ftyp" and header[8:12] != b"qt  "


def file_inside(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"Unsafe relative path in manifest: {relative!r}")
    result = root / path
    if not result.resolve().is_relative_to(root):
        raise ValueError(f"Path escapes the root: {relative!r}")
    return result


def load_manifest(prepare_root: Path) -> list[dict[str, str]]:
    manifest = prepare_root / "operations" / "prepare" / "manifest.jsonl"
    entries: list[dict[str, str]] = []
    with manifest.open(encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid manifest entry on line {number}")
            if any(not isinstance(entry.get(key), str) for key in (
                "folder", "old_name", "prepared", "status"
            )):
                raise ValueError(f"Invalid manifest fields on line {number}")
            if entry["status"] not in {"ready", "failed"}:
                raise ValueError(f"Invalid status on line {number}")
            action = entry.setdefault("action", "webp_rename")
            if action not in {
                "webp_rename", "jpeg_rename", "png_rename", "mp4_rename",
                "edited_metadata", "gif_timezone", "numbered_sidecar",
            }:
                raise ValueError(f"Invalid action on line {number}")
            folder = entry["folder"]
            old_name = entry["old_name"]
            if Path(folder).name != folder or Path(old_name).name != old_name:
                raise ValueError(f"Unsafe name on line {number}")
            if action == "webp_rename":
                if Path(old_name).suffix.lower() not in {".jpg", ".jpeg"}:
                    raise ValueError(f"Expected a JPEG name on line {number}")
                new_name = Path(old_name).stem + ".webp"
            elif action == "jpeg_rename":
                if Path(old_name).suffix.lower() not in {".png", ".heic", ".heif"}:
                    raise ValueError(f"Expected a PNG/HEIC/HEIF name on line {number}")
                new_name = Path(old_name).stem + ".jpg"
            elif action == "png_rename":
                if Path(old_name).suffix.lower() not in {".jpg", ".jpeg"}:
                    raise ValueError(f"Expected a JPEG name on line {number}")
                new_name = Path(old_name).stem + ".png"
            elif action == "mp4_rename":
                if re.search(r"\.MP(?:~\d+)?$", old_name, re.IGNORECASE):
                    new_name = old_name + ".mp4"
                elif Path(old_name).suffix.lower() in {".mov", ".mkv"}:
                    new_name = Path(old_name).stem + ".mp4"
                else:
                    raise ValueError(f"Expected a MOV/MKV/MP name on line {number}")
            elif action == "gif_timezone":
                if Path(old_name).suffix.lower() != ".gif":
                    raise ValueError(f"Expected a GIF name on line {number}")
                new_name = old_name
            elif action == "numbered_sidecar":
                if not re.search(r"\(\d+\)\.[^.]+$", old_name):
                    raise ValueError(f"Expected a numbered filename on line {number}")
                new_name = old_name
            else:
                if not Path(old_name).stem.endswith("-edited"):
                    raise ValueError(f"Expected an edited image on line {number}")
                new_name = old_name
            expected = str(Path(folder) / new_name)
            if entry["prepared"] != expected:
                raise ValueError(f"Unexpected prepared path on line {number}")
            entries.append(entry)
    return entries


def plan_operations(
    prepare_root: Path, target_root: Path, entries: list[dict[str, str]]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    plan: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    prepared_by_name: dict[str, list[tuple[dict[str, str], Path]]] = {}
    for entry in entries:
        if entry["status"] == "failed":
            warnings.append({
                "status": "warning", "old_name": entry["old_name"],
                "reason": f"Prepare failed for {entry['prepared']}",
            })
            continue
        prepared = file_inside(prepare_root, entry["prepared"])
        if not prepared.is_file() or prepared.is_symlink():
            raise ValueError(f"Prepared file is missing or is a symlink: {prepared}")
        if entry["action"] == "webp_rename" and not is_webp(prepared):
            raise ValueError(f"Prepared file is not WebP: {prepared}")
        if entry["action"] == "jpeg_rename" and not is_jpeg(prepared):
            raise ValueError(f"Prepared file is not JPEG: {prepared}")
        if entry["action"] == "png_rename" and not is_png(prepared):
            raise ValueError(f"Prepared file is not PNG: {prepared}")
        if entry["action"] == "mp4_rename" and not is_mp4(prepared):
            raise ValueError(f"Prepared file is not MP4: {prepared}")
        if entry["action"] == "gif_timezone" and not is_gif(prepared):
            raise ValueError(f"Prepared file is not GIF: {prepared}")
        prepared_by_name.setdefault(entry["old_name"], []).append((entry, prepared))

    wanted_names = {entry["old_name"] for entry in entries}
    targets_by_name: dict[str, list[Path]] = {name: [] for name in wanted_names}
    for path in target_root.rglob("*"):
        if path.name in targets_by_name and path.is_file() and not path.is_symlink():
            targets_by_name[path.name].append(path)

    for old_name in sorted(wanted_names, key=str.casefold):
        matches = sorted(targets_by_name[old_name], key=lambda path: str(path).casefold())
        if not matches:
            warnings.append({
                "status": "warning", "old_name": old_name,
                "reason": "No counterpart found in target directory",
            })
            continue
        candidates = sorted(
            prepared_by_name.get(old_name, []), key=lambda item: str(item[1]).casefold()
        )
        if not candidates:
            continue
        for old in matches:
            compatible = [
                candidate for candidate in candidates
                if candidate[0]["action"] == "edited_metadata"
                or (candidate[0]["action"] == "webp_rename" and is_webp(old))
                or (candidate[0]["action"] == "jpeg_rename" and is_jpeg(old))
                or (candidate[0]["action"] == "png_rename" and is_png(old))
                or (candidate[0]["action"] == "mp4_rename" and is_mp4(old))
                or (candidate[0]["action"] == "gif_timezone" and is_gif(old))
                or (candidate[0]["action"] == "numbered_sidecar" and is_jpeg(old))
            ]
            if not compatible:
                warnings.append({
                    "status": "warning", "old_name": old_name,
                    "target": str(old), "reason": "Target format does not match any prepared version",
                })
                continue
            old_hash = digest(old)
            hash_matches = [
                candidate for candidate in compatible
                if candidate[0].get("source_sha256") == old_hash
            ]
            choices = hash_matches or compatible
            selected_entry, prepared = choices[0]
            if len(choices) > 1 and len({digest(path) for _, path in choices}) > 1:
                warnings.append({
                    "status": "warning", "old_name": old_name,
                    "target": str(old),
                    "reason": f"Several prepared versions match; using {selected_entry['prepared']}",
                })
            elif not hash_matches and len(compatible) > 1:
                warnings.append({
                    "status": "warning", "old_name": old_name,
                    "target": str(old),
                    "reason": f"No source hash matched; using {selected_entry['prepared']}",
                })
            new = old.with_name(prepared.name)
            if new != old and (new.exists() or new.is_symlink()):
                warnings.append({
                    "status": "warning", "old_name": old_name,
                    "target": str(old), "reason": f"Destination already exists: {new}",
                })
                continue
            plan.append({
                "old": str(old), "new": str(new), "prepared": str(prepared),
                "status": "planned",
            })
    return plan, warnings


def write_record(file, record: dict[str, str]) -> None:
    file.write(json.dumps(record, ensure_ascii=False) + "\n")
    file.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prepare_directory", help="Result directory of --write prepare")
    parser.add_argument("target_directory", help="Previously processed photo directory")
    parser.add_argument("--dry-run", action="store_true", help="Write and print the plan without replacing files")
    args = parser.parse_args()

    prepare_root = Path(args.prepare_directory).expanduser().resolve()
    target_root = Path(args.target_directory).expanduser().resolve()
    if not prepare_root.is_dir() or not target_root.is_dir():
        parser.error("Both directories must exist")
    if prepare_root == target_root or prepare_root.is_relative_to(target_root) or target_root.is_relative_to(prepare_root):
        parser.error("Prepare and target directories must be separate")

    log_dir = prepare_root / "operations" / "fix"
    log_dir.mkdir(parents=True, exist_ok=True)
    run_name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    log_path = log_dir / f"{run_name}.jsonl"
    print(f"Operations log: {log_path}")
    try:
        entries = load_manifest(prepare_root)
        plan, warnings = plan_operations(prepare_root, target_root, entries)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        with log_path.open("w", encoding="utf-8") as log_file:
            write_record(log_file, {"status": "blocked", "error": str(error)})
        print(f"Cannot prepare replacement plan: {error}", file=sys.stderr)
        return 1

    errors = 0
    with log_path.open("w", encoding="utf-8") as log_file:
        for warning in warnings:
            write_record(log_file, warning)
            print(f"Warning: {warning['old_name']}: {warning['reason']}", file=sys.stderr)
        for operation in plan:
            write_record(log_file, operation)
            print(f"{operation['old']} -> {operation['new']}")
            if args.dry_run:
                write_record(log_file, {**operation, "status": "dry-run"})
                continue

            old = Path(operation["old"])
            new = Path(operation["new"])
            prepared = Path(operation["prepared"])
            temp_name = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix=f".{new.name}.", suffix=".tmp", dir=new.parent,
                    delete=False,
                ) as temp_file:
                    temp_name = Path(temp_file.name)
                shutil.copy2(prepared, temp_name)
                if digest(temp_name) != digest(prepared):
                    raise OSError("Copied file failed checksum verification")
                if not old.is_file() or (new != old and new.exists()):
                    raise OSError("Target changed after plan was created")
                os.replace(temp_name, new)
                if new != old:
                    old.unlink()
                write_record(log_file, {**operation, "status": "replaced"})
            except OSError as error:
                errors += 1
                write_record(log_file, {**operation, "status": "failed", "error": str(error)})
                print(f"Failed: {old}: {error}", file=sys.stderr)
            finally:
                if temp_name is not None:
                    temp_name.unlink(missing_ok=True)

    print(
        f"{'Planned' if args.dry_run else 'Replaced'} {len(plan) - errors} file(s); "
        f"{len(warnings)} warning(s); {errors} error(s)"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
