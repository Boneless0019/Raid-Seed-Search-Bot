"""Check your seed files, build the local seed pack, or turn a spreadsheet (CSV) into a seed file.

Read everything in the data folder (and any .zip files there) and show what the bot sees:
    python tools/check_data.py

Convert a CSV export (e.g. saved from Excel or Google Sheets) into a seed file:
    python tools/check_data.py convert my_seeds.csv data/my_seeds.json

The CSV needs a header row. Column names are matched loosely ("species" or "Pokemon",
"shiny" or "IsShiny", "tera_type" or "Tera"). Each row needs at least a Pokémon and a seed.
Put game, map and star level in columns or in the file's folder names.
"""

from __future__ import annotations

import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from seedbot.config import Settings  # noqa: E402
from seedbot.data import parse_records  # noqa: E402
from seedbot.pack import PackStore  # noqa: E402
from seedbot.raid import raid_command  # noqa: E402


def check() -> int:
    settings = Settings.from_env()
    store = PackStore(settings.data_dir, legacy_dir=settings.legacy_data_dir, max_per_combo=settings.max_seeds_per_combo)
    print(f"Looking for seed files (.json and .zip) in {settings.data_dir}\n")
    started = time.monotonic()
    store.refresh(progress=lambda text: print(f"  … {text}"))
    reports = store.files()
    if not reports:
        print("No seed files found yet. See 'Adding seed data' in README.md.")
        return 0
    print()
    problems = 0
    for r in reports:
        if r.error:
            problems += 1
            print(f"  ✗  {r.key}\n       can't be read: {r.error}")
            continue
        where = f"{r.game} · {r.map_name} · {r.stars or '?'}★ · {r.category or 'no reward list name'}"
        print(f"  ✓  {r.key}\n       {where}: {r.raids:,} raids" + (f", {r.skipped} skipped" if r.skipped else ""))
    print()
    for game, maps in store.summary().items():
        print(f"  {game:8} " + "  ".join(f"{m} {c:,}" for m, c in maps.items()))

    index = store.current()
    if index is not None:
        no_command = 0
        for game, maps in store.summary().items():
            for map_name in maps:
                for seed in index.place(game, map_name).everything():
                    if raid_command(seed) is None:
                        no_command += 1
        if no_command:
            print(f"\n  {no_command:,} raid(s) have no 1-7★ level, so they get no raid command.")
    print(f"\nOn disk: {store.size_on_disk() / 1e6:.1f} MB (pack in {settings.data_dir / '.pack'})")
    print(f"Took {time.monotonic() - started:.1f}s")
    return 1 if problems else 0


def convert(src: Path, dest: Path) -> int:
    with src.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [dict(row) for row in csv.DictReader(handle)]
    raids = parse_records(rows, source=str(src))
    if not raids:
        print("No usable rows found. Each row needs a Pokémon and a seed.")
        return 1
    out = []
    for raid in raids:
        record = {
            "species": raid.pokemon,
            "seed": f"{raid.seed:08X}" if isinstance(raid.seed, int) else raid.seed,
            "tera_type": raid.tera,
            "shiny": "Yes" if raid.shiny else "No",
        }
        record.update({k.lower(): v for k, v in raid.stats.items()})
        record.update({k.lower(): v for k, v in raid.info.items()})
        record.update({k.lower(): v for k, v in raid.body.items()})
        if raid.stars:
            record["stars"] = raid.stars
        if raid.story_progress is not None:
            record["StoryProgress"] = raid.story_progress
        record["rewards"] = [{"name": name, "count": count} for name, count in raid.rewards]
        out.append(record)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8") as handle:
        json.dump({"seeds": out}, handle, indent=1, ensure_ascii=False)
    print(f"Wrote {len(out)} raids to {dest} (skipped {len(rows) - len(out)} rows).")
    return 0


def main(argv: list) -> int:
    if len(argv) >= 1 and argv[0] == "convert":
        if len(argv) != 3:
            print(__doc__)
            return 2
        return convert(Path(argv[1]), Path(argv[2]))
    if argv:
        print(__doc__)
        return 2
    return check()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
