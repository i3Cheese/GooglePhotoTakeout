# Google Photos Takeout metadata

`process_takeout_metadata.py` requires Python 3.10+ and ExifTool. The source directory must contain `Google Photos/Photos from ...` folders. The output directory must be separate from the source.

## Repair mislabeled and edited images

```sh
python3 process_takeout_metadata.py /path/to/Takeout /path/to/prepared --write prepare
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output --dry-run
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output
```

`prepare` processes only WebP containers named `.jpg`/`.jpeg`, JPEG containers named `.png`, and `-edited` images that must use their original image's sidecar. It writes WebP as `.webp` and JPEG as `.jpg`, with Takeout metadata, in the corresponding folders under `/path/to/prepared`. It also writes `operations/prepare/manifest.jsonl`, per-file diff reports, and `old_names.txt` for each affected folder. The manifest includes a hash of each original file to distinguish duplicate names across albums.

`fix` finds old files by filename anywhere under `/path/to/old-output`, regardless of the album paths in Takeout. It replaces every matching copy, renaming `.png` JPEGs to `.jpg` or updating an edited image in place. When several prepared files have the same original name, it uses the original file hash to select the matching version; if it cannot distinguish them, it warns and uses the first prepared version in sorted order. Missing counterparts, failed prepare entries, and existing destination names produce warnings and are skipped. `--dry-run` prints and records the plan without replacing files. Each run writes a JSONL operations log under `/path/to/prepared/operations/fix/`.

Regular `--write image` and `--write diff` also recognize these cases. Image mode writes files with corrected extensions and uses the original sidecar for `-edited` images when necessary; diff mode reports the rename and metadata changes.

## Audit a processed directory

```sh
python3 audit_output.py /path/to/processed > bad_files.txt 2> audit.log
```

The audit walks the directory recursively. Standard output contains only relative paths of problematic files, one per line. Standard error contains the error type for each path and a summary. It checks the detected file format against the extension, filesystem creation and modification times, capture date metadata, and consistency between available timestamps. Optional title, description, and GPS fields are not required because a processed directory does not contain the Takeout sidecars needed to know which files should have them. Non-media files are checked for format mismatches when ExifTool identifies their type and for a valid modification time.
