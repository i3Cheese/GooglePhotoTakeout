# Google Photos Takeout metadata

`process_takeout_metadata.py` requires Python 3.10+ and ExifTool. The source directory must contain `Google Photos/Photos from ...` folders. The output directory must be separate from the source.

## Repair mislabeled and edited media

```sh
python3 process_takeout_metadata.py /path/to/Takeout /path/to/prepared --write prepare
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output --dry-run
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output
```

`prepare` handles mislabeled WebP, JPEG, PNG, and MP4 files; `-edited` images using their original sidecar; numbered files such as `photo(1).jpg` whose JSON is named `photo.jpg.supplemental-metadata(1).json`; and GIF capture dates that need an explicit UTC offset in XMP. Pixel Motion Photo `.MP`, `.MP~2`, and `.MP~3` components become `.mp4` files and use their matching JPEG companion sidecars. It writes corrected files under `/path/to/prepared`, plus `operations/prepare/manifest.jsonl`, per-file diff reports, and `old_names.txt` for each affected folder. The manifest includes a hash of each original file to distinguish duplicate names across albums. Source Motion Photo videos whose embedded time differs from the JPEG sidecar are listed in `motion_video_time_conflicts.txt`.

`fix` finds old files by filename anywhere under `/path/to/old-output`, regardless of the album paths in Takeout. It replaces every matching copy, renaming files when the format requires it or updating GIF, numbered, and edited files in place. When several prepared files have the same original name, it uses the original file hash to select the matching version; if it cannot distinguish them, it warns and uses the first prepared version in sorted order. Missing counterparts, failed prepare entries, and existing destination names produce warnings and are skipped. `--dry-run` prints and records the plan without replacing files. Each run writes a JSONL operations log under `/path/to/prepared/operations/fix/`.

Regular `--write image` and `--write diff` also recognize these cases. Image mode writes files with corrected extensions and sidecar metadata; diff mode reports the rename and metadata changes. The existing QuickTime timezone handling for video metadata is separate from these format and sidecar repairs.

## Audit a processed directory

```sh
python3 audit_output.py /path/to/processed > bad_files.txt 2> audit.log
```

The audit walks the directory recursively. Standard output contains only relative paths of problematic files, one per line. Standard error contains the error type for each path and a summary. It checks the detected file format against the extension and capture date metadata. It checks consistency between embedded timestamps for images, but does not compare QuickTime and XMP timestamps within videos. Filesystem creation and modification times are not checked because copying or editing an archive may change them. Optional title, description, and GPS fields are not required because a processed directory does not contain the Takeout sidecars needed to know which files should have them. Non-media files are checked only for format mismatches when ExifTool identifies their type.
