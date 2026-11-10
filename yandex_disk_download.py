#!/bin/sh
"exec" "`dirname $0`/.venv/bin/python" "$0" "$@"
"""Download images from Yandex Disk and restore their first-upload timestamp."""

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import requests

API_BASE = "https://cloud-api.yandex.net/v1/disk"
PAGE_SIZE = 1000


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
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def exif_offset(value: dt.datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        return "+00:00"
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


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


def walk_images(
    session: requests.Session,
    remote_root: str,
) -> Iterator[dict[str, Any]]:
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
                continue

            if item_type != "file":
                continue

            media_type = (item.get("media_type") or "").lower()
            mime_type = (item.get("mime_type") or "").lower()

            if media_type == "image" or mime_type.startswith("image/"):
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
        raise ValueError(f"Unsafe path returned by API: {remote_file}")

    return output_dir.joinpath(*relative.parts)


def download_file(
    api_session: requests.Session,
    download_session: requests.Session,
    remote_path: str,
    target: Path,
    expected_size: int | None,
    overwrite: bool,
) -> bool:
    """Download to a temporary file and atomically rename it into place.

    Returns True when a new download was performed.
    """

    if target.exists() and not overwrite:
        if (
            expected_size is not None
            and target.is_file()
            and target.stat().st_size == expected_size
        ):
            return False

        raise FileExistsError(
            f"{target} already exists but its size differs "
            "(or cannot be checked). "
            "Use --overwrite to download it again."
        )

    link_data = api_get_json(
        api_session,
        "/resources/download",
        path=remote_path,
    )

    href = link_data.get("href")

    if not href:
        raise RuntimeError(f"Download URL missing for {remote_path}")

    target.parent.mkdir(parents=True, exist_ok=True)

    temporary = target.with_name(target.name + ".part")

    try:
        # Use a separate session so the OAuth token is not sent
        # to the temporary download URL returned by Yandex.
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


def read_exif_dates(
    exiftool: str,
    file_path: Path,
) -> dict[str, str]:
    """Read EXIF date tags relevant to CreateDate selection."""

    command = [
        exiftool,
        "-json",
        "-s",
        "-EXIF:CreateDate",
        "-EXIF:DateTimeOriginal",
        "-EXIF:OffsetTimeOriginal",
        "-EXIF:SubSecTimeOriginal",
        str(file_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            details or f"exiftool exited with status {result.returncode}"
        )

    data = json.loads(result.stdout)
    return data[0] if data else {}


def write_create_date_if_missing(
    exiftool: str,
    file_path: Path,
    uploaded_at: dt.datetime,
) -> str:
    """Set EXIF:CreateDate only when absent.

    Priority:
      1. Keep an existing CreateDate unchanged.
      2. Otherwise copy DateTimeOriginal (and its offset/subseconds).
      3. Otherwise use the Yandex Disk object's created timestamp.

    Returns the source used:
      "existing", "DateTimeOriginal", or "Yandex created".
    """

    metadata = read_exif_dates(exiftool, file_path)

    if metadata.get("CreateDate"):
        return "existing"

    date_time_original = metadata.get("DateTimeOriginal")

    if date_time_original:
        tags_to_write = [
            f"-EXIF:CreateDate={date_time_original}"
        ]

        if metadata.get("OffsetTimeOriginal"):
            tags_to_write.append(
                "-EXIF:OffsetTimeDigitized="
                f"{metadata['OffsetTimeOriginal']}"
            )

        if metadata.get("SubSecTimeOriginal"):
            tags_to_write.append(
                "-EXIF:SubSecTimeDigitized="
                f"{metadata['SubSecTimeOriginal']}"
            )

        source = "DateTimeOriginal"

    else:
        tags_to_write = [
            (
                "-EXIF:CreateDate="
                f"{uploaded_at.strftime('%Y:%m:%d %H:%M:%S')}"
            ),
            (
                "-EXIF:OffsetTimeDigitized="
                f"{exif_offset(uploaded_at)}"
            ),
        ]

        source = "Yandex created"

    command = [
        exiftool,
        "-overwrite_original",
        "-P",
        *tags_to_write,
        str(file_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            details or f"exiftool exited with status {result.returncode}"
        )

    return source


def set_file_modify_date(
    file_path: Path,
    created: dt.datetime,
) -> None:
    stat = file_path.stat()
    timestamp = created.timestamp()

    # Keep access time as-is; only change modification time.
    os.utime(
        file_path,
        (stat.st_atime, timestamp),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Download images from Yandex Disk. Keep an existing "
            "EXIF:CreateDate; otherwise copy DateTimeOriginal, "
            "falling back to the Yandex 'created' timestamp. "
            "Set filesystem modification time to Yandex 'created'."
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
        help='Yandex Disk folder to download (default: "disk:/")',
    )

    parser.add_argument(
        "--token",
        default=os.environ.get("YANDEX_DISK_TOKEN"),
        help="OAuth token; preferably set YANDEX_DISK_TOKEN instead",
    )

    parser.add_argument(
        "--exiftool",
        default="exiftool",
        help="ExifTool executable (default: exiftool)",
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download and replace files already present locally",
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

    remote_root = normalize_remote_path(args.remote_path)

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

    downloaded = 0
    reused = 0
    processed = 0
    failed = 0
    missing_created = 0

    create_date_existing = 0
    create_date_from_original = 0
    create_date_from_yandex = 0

    try:
        for item in walk_images(api_session, remote_root):
            remote_path = item["path"]
            name = item.get("name", remote_path)
            created_raw = item.get("created")

            if not created_raw:
                log(f"SKIP (no created timestamp): {remote_path}")
                missing_created += 1
                continue

            try:
                created = parse_api_datetime(created_raw)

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

                exif_error = None
                create_date_source = None

                try:
                    create_date_source = write_create_date_if_missing(
                        exiftool,
                        target,
                        created,
                    )
                except Exception as exc:
                    # Keep FileModifyDate even if EXIF is unsupported.
                    exif_error = str(exc)

                # FileModifyDate always represents the first-upload
                # timestamp from Yandex, regardless of the EXIF source.
                set_file_modify_date(target, created)

                if exif_error:
                    failed += 1
                    log(
                        f"WARN (FileModifyDate set, EXIF failed): "
                        f"{target}: {exif_error}"
                    )
                else:
                    processed += 1

                    if create_date_source == "existing":
                        create_date_existing += 1
                    elif create_date_source == "DateTimeOriginal":
                        create_date_from_original += 1
                    elif create_date_source == "Yandex created":
                        create_date_from_yandex += 1

                    log(
                        f"OK: {target}  "
                        f"CreateDate={create_date_source}; "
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
        f"processed={processed}, "
        f"downloaded={downloaded}, "
        f"reused={reused}, "
        f"failed={failed}, "
        f"missing_created={missing_created}, "
        f"CreateDate(existing={create_date_existing}, "
        f"from_DateTimeOriginal={create_date_from_original}, "
        f"from_Yandex={create_date_from_yandex})"
    )

    return 1 if failed or missing_created else 0


if __name__ == "__main__":
    raise SystemExit(main())
