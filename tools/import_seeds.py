"""Pack seed files into small chunks and upload them for the bot.

Run this whenever you have new seed files: on your PC, or as a one-off job on
your host. It reads each zip *as it downloads* and handles one seed file at a
time, so even the 1.7 GB shiny seeds zip needs only about 100 MB of memory and
a few hundred MB of disk (it fits Railway's free plan).

Give it Google Drive file links (or just the file ids), other links, .zip or
.json files, or folders. Drive files must be shared as "Anyone with the link":

    python tools/import_seeds.py \\
        "https://drive.google.com/file/d/MINTS_FILE_ID/view?usp=sharing" \\
        BOTTLE_CAPS_FILE_ID HERBA_FILE_ID SHINY_FILE_ID

Or list them once in SEED_SOURCES (spaces or commas between them) and run it
with nothing after it.

The pack goes to the bucket in your environment or .env (BUCKET,
ACCESS_KEY_ID, SECRET_ACCESS_KEY, REGION, ENDPOINT: the names Railway's
Storage Buckets use). To try it without a bucket, write to a folder:

    python tools/import_seeds.py mints.zip --out data/.pack

Running it again is cheap: a link whose file hasn't changed isn't downloaded
again, files already packed are skipped, and only new chunks are uploaded.
Keep the work folder (default: seed-import) between runs for that; without
it everything is simply read again. Anything you leave off the list is
removed from the pack.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import resource
import sys
import time
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from seedbot.pack import CHUNK_ROWS, LocalStorage, PackBuilder, bucket_from_env  # noqa: E402
from seedbot.sources import input_for  # noqa: E402


def _peak_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1 << 20) if sys.platform == "darwin" else peak / 1024


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sources", nargs="*",
                        help="Drive file links or ids, other links, .zip/.json files, or folders "
                             "(default: SEED_SOURCES)")
    parser.add_argument("--out", type=Path, help="write the pack to this folder instead of the bucket")
    parser.add_argument("--work", type=Path, default=Path(os.getenv("SEED_IMPORT_WORK", ROOT / "seed-import")),
                        help="folder that remembers what's packed already (default: seed-import)")
    parser.add_argument("--chunk-rows", type=int, default=CHUNK_ROWS,
                        help=f"most raids per chunk (default {CHUNK_ROWS:,}, about 4-5 MB)")
    parser.add_argument("--max-per-combo", type=int, default=0,
                        help="keep at most this many raids per Pokémon/Tera/shiny/stars in each file "
                             "(default 0: keep every seed)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        load_dotenv(ROOT / ".env")

    names = args.sources or [s for s in re.split(r"[\s,]+", os.getenv("SEED_SOURCES", "")) if s]
    if not names:
        parser.error("say what to import: Drive links or file ids, zips, or folders (or set SEED_SOURCES)")
    try:
        inputs = [input_for(name) for name in names]
    except FileNotFoundError as exc:
        parser.error(f"not found, and not a link or Drive file id: {exc}")

    if args.out:
        storage = LocalStorage(args.out)
    else:
        storage = bucket_from_env()
        if storage is None:
            parser.error("no bucket set: put BUCKET, ACCESS_KEY_ID, SECRET_ACCESS_KEY, REGION and ENDPOINT "
                         "in the environment or .env, or use --out FOLDER")

    started = time.monotonic()
    print(f"Importing {len(inputs)} source(s) into {storage.describe()}")
    builder = PackBuilder(args.work, storage, args.chunk_rows, args.max_per_combo)
    result = builder.update(inputs, progress=lambda text: print(f"  … {text}", flush=True))

    problems = [row for row in builder.files() if row[-1]]
    for row in problems:
        print(f"  ✗ {row[0]}: {row[-1]}")
    print()
    print(f"Seeds in the pack:  {result.raids:,}")
    print(f"Pack size:          {result.bytes / 1e6:,.1f} MB in {result.chunks:,} chunks")
    print(f"Files read now:     {result.files_read:,}")
    print(f"Uploaded now:       {result.uploaded:,} files, {result.uploaded_bytes / 1e6:,.1f} MB")
    print(f"Removed:            {result.deleted:,} files nothing uses any more")
    print(f"Peak memory:        {_peak_mb():,.0f} MB")
    print(f"Took {time.monotonic() - started:,.0f}s." + (" Running bots pick up the new pack within 10 minutes."
                                                       if result.changed else " Nothing changed."))
    if result.problems:
        print(f"\n{result.problems} problem(s); see above. Run it again to retry.")
    return 1 if result.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
