"""Check your seed files, or turn a spreadsheet (CSV) into one.

Check everything in the data folder:
    python tools/check_data.py

Convert a CSV export (e.g. saved from Excel or Google Sheets) into a seed file:
    python tools/check_data.py convert my_seeds.csv data/Scarlet/paldea.json

The CSV needs a header row. Column names are matched loosely, so "Species" works
for "Pokemon" and "Shiny" for "IsShiny". At minimum each row needs a Pokémon name
and a seed.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from seedbot.config import Settings  # noqa: E402
from seedbot.data import GAMES, MAPS, DataInvalid, DataMissing, SeedStore, parse_records  # noqa: E402
from seedbot.raid import pick_story_progress  # noqa: E402


def check() -> int:
    settings = Settings.from_env()
    store = SeedStore(settings.data_dir, legacy_dir=settings.legacy_data_dir)
    print(f"Looking for seed files in {settings.data_dir}\n")
    found = 0
    problems = 0
    for game in GAMES:
        for map_name in MAPS:
            label = f"{game:8} {map_name:10}"
            try:
                seeds = store.load(game, map_name)
            except DataMissing:
                print(f"  -  {label} missing  (expected {settings.data_dir / game / MAPS[map_name]})")
                continue
            except DataInvalid as exc:
                problems += 1
                print(f"  ✗  {label} can't be read: {exc.reason}")
                continue
            found += 1
            shiny = sum(s.shiny for s in seeds)
            no_level = sum(1 for s in seeds if s.level is None)
            no_command = sum(1 for s in seeds if pick_story_progress(s) is None)
            print(f"  ✓  {label} {len(seeds)} raids, {shiny} shiny  ({store.path_for(game, map_name)})")
            if no_level:
                print(f"       {no_level} raid(s) have no 1-7 difficulty, so they get no raid command")
            if no_command and no_command != no_level:
                print(f"       {no_command - no_level} raid(s) can't build a raid command")
    print()
    if not found:
        print("No seed files found yet. See 'Adding seed data' in README.md.")
    return 1 if problems else 0


def convert(src: Path, dest: Path) -> int:
    with src.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [dict(row) for row in csv.DictReader(handle)]
    seeds = parse_records(rows, source=str(src))
    if not seeds:
        print("No usable rows found. Each row needs a Pokémon name and a seed.")
        return 1
    out = []
    for s in seeds:
        record = {"Pokemon": s.pokemon, "Seed": s.seed, "Tera": s.tera, "IsShiny": "Yes" if s.shiny else "No"}
        record.update(s.stats)
        record.update({k: v for k, v in s.info.items() if k != "Tera"})
        record.update(s.body)
        record.update({"Rewards": s.rewards, "Difficulty": s.difficulty})
        if s.story_progress is not None:
            record["StoryProgress"] = s.story_progress
        out.append(record)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8") as handle:
        json.dump(out, handle, indent=2, ensure_ascii=False)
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
