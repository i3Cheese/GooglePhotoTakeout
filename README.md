# Google Photos Takeout metadata

`process_takeout_metadata.py` requires Python 3.10+ and ExifTool. The source directory must contain `Google Photos/Photos from ...` folders. The output directory must be separate from the source.

## Repair WebP files named `.jpg`

```sh
python3 process_takeout_metadata.py /path/to/Takeout /path/to/prepared --write prepare
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output --dry-run
python3 fix_prepared_webp.py /path/to/prepared /path/to/old-output
```

`prepare` processes only WebP containers whose names end in `.jpg` or `.jpeg`. It writes corrected `.webp` files with Takeout metadata in the corresponding folders under `/path/to/prepared`. It also writes `operations/prepare/manifest.jsonl`, per-file diff reports, and `old_jpg_names.txt` for each affected folder. The manifest includes a hash of each original file to distinguish duplicate names across albums.

`fix` finds old files by filename anywhere under `/path/to/old-output`, regardless of the album paths in Takeout. It replaces every matching copy. When several prepared files have the same original name, it uses the original file hash to select the matching version; if it cannot distinguish them, it warns and uses the first prepared version in sorted order. Missing counterparts, failed prepare entries, and existing `.webp` destinations produce warnings and are skipped. `--dry-run` prints and records the plan without replacing files. Each run writes a JSONL operations log under `/path/to/prepared/operations/fix/`.

Regular `--write image` and `--write diff` also recognize mislabeled WebP files. Image mode writes them with `.webp` names; diff mode reports the rename and metadata changes.
