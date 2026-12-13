"""Checks every search filter against Cam's real seed files.

These run only where the files are: set SEED_FILES_DIR to a folder holding them
(unzipped folders or the .zip files). Each check compares what the bot finds
with what the JSON files themselves say.
"""

import json
import os
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from seedbot.data import MAPS, map_from_text
from seedbot.pack import CHUNK_ROWS, PackStore
from seedbot.raid import raid_command

ROOT = Path(os.getenv("SEED_FILES_DIR", "/mnt/project-files/raid-seed-search-bot/seeds/mints"))
pytestmark = pytest.mark.skipif(not ROOT.is_dir(), reason="real seed files not available here")


def source_files():
    """(name, parsed json) for every seed file under ROOT, read the plain way."""
    for path in sorted(ROOT.rglob("*")):
        if path.suffix.lower() == ".json":
            yield str(path), json.loads(path.read_text(encoding="utf-8-sig"))
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as archive:
                for member in archive.namelist():
                    if member.lower().endswith(".json"):
                        yield f"{path}::{member}", json.loads(archive.read(member).decode("utf-8-sig"))


@pytest.fixture(scope="module")
def truth():
    """Every raid the files hold, keyed by (game, map), as plain dicts."""
    raids = defaultdict(list)
    for name, data in source_files():
        meta = data["meta"]
        place = (meta["game"], map_from_text(meta["map_name"]))
        assert place[1] == MAPS[meta["map_id"]], name
        for s in data["seeds"]:
            totals = Counter()
            for r in s["rewards"]:
                totals[r["name"]] += r["count"]
            raids[place].append({
                "seed": s["seed"].upper(), "species": s["species"], "tera": s["tera_type"],
                "shiny": s["shiny"] == "Yes", "stars": meta["stars"], "stage": meta["stage"],
                "ivs": [s[k] for k in ("hp", "atk", "def", "spa", "spd", "spe")],
                "nature": s["nature"], "ability": s["ability"], "gender": s["gender"], "rewards": dict(totals),
            })
    assert raids, "no seed files found"
    return raids


@pytest.fixture(scope="module", params=[CHUNK_ROWS, 37], ids=["normal-chunks", "tiny-chunks"])
def index(request, tmp_path_factory):
    # tiny chunks split every list across many files, to check searches that span chunks
    store = PackStore(ROOT, legacy_dir=ROOT / "none", work_dir=tmp_path_factory.mktemp("pack"),
                      chunk_rows=request.param)
    store.refresh()
    assert not [r for r in store.files() if r.error]
    return store.current()


def key(seed):
    return seed.seed if hasattr(seed, "seed") else seed["seed"]


def test_every_raid_is_loaded_with_the_right_details(truth, index):
    for (game, map_name), expected in truth.items():
        loaded = {s.seed: s for s in index.place(game, map_name).everything()}
        assert len(loaded) == len({e["seed"] for e in expected}), (game, map_name)
        for e in expected:
            s = loaded[e["seed"]]
            assert (s.pokemon, s.tera, s.shiny, s.stars) == (e["species"], e["tera"], e["shiny"], e["stars"])
            assert [int(s.stats[k]) for k in ("HP", "Atk", "Def", "SpA", "SpD", "Spe")] == e["ivs"]
            assert (s.info["Nature"], s.info["Ability"], s.info["Gender"]) == (e["nature"], e["ability"], e["gender"])
            assert dict(s.rewards) == e["rewards"]
            assert (s.game, s.map_name) == (game, map_name)


def test_pokemon_search_with_every_filter_matches_the_files(truth, index):
    checked = 0
    for (game, map_name), expected in truth.items():
        place = index.place(game, map_name)
        for species in {e["species"] for e in expected}:
            found = place.by_species(place.match_species(species))
            for tera in [None] + sorted({e["tera"] for e in expected}):
                for shiny in (None, True, False):
                    for stars in (None, 5, 6):
                        want = {
                            e["seed"] for e in expected if e["species"] == species
                            and (tera is None or e["tera"] == tera) and (shiny is None or e["shiny"] == shiny)
                            and (stars is None or e["stars"] == stars)
                        }
                        got = found.narrow(tera, shiny, stars)
                        assert {key(s) for s in got} == want, (game, map_name, species, tera, shiny, stars)
                        assert got.count == len(want)
                        checked += 1
    assert checked > 1000


def test_counts_in_the_menus_match_the_files(truth, index):
    for (game, map_name), expected in truth.items():
        place = index.place(game, map_name)
        assert place.count == len(expected)
        assert set(place.species()) == {e["species"] for e in expected}
        for combo in place.combos():
            assert combo.raids == sum(
                1 for e in expected if (e["species"], e["tera"], e["shiny"], e["stars"])
                == (combo.species, combo.tera, combo.shiny, combo.stars)
            )


def test_reward_search_finds_every_raid_that_drops_the_item(truth, index):
    for (game, map_name), expected in truth.items():
        place = index.place(game, map_name)
        categories = dict(place.categories())
        assert categories == {"mints": len(expected)}
        items = [name for name, _ in place.reward_items("mints")]
        assert set(items) == {item for e in expected for item in e["rewards"]}
        assert items[0].endswith("Mint")  # the mints come first in the item menu
        for item in items:
            for stars in (None, 5, 6):
                want = [e for e in expected if item in e["rewards"] and (stars is None or e["stars"] == stars)]
                got = list(place.by_category("mints", item).narrow(stars=stars))
                assert {key(s) for s in got} == {e["seed"] for e in want}, (game, map_name, item, stars)
                counts = [dict(s.rewards)[item] for s in got]
                assert counts == sorted(counts, reverse=True)  # most of that item first


def test_random_shiny_only_gives_shinies_from_the_right_place(truth, index):
    for (game, map_name), expected in truth.items():
        place = index.place(game, map_name)
        shinies = {e["seed"] for e in expected if e["shiny"]}
        assert place.shinies().count == len(shinies)
        if not shinies:
            assert place.shinies().random() is None
        for _ in range(20):
            pick = place.everything().random()
            assert pick.seed in {e["seed"] for e in expected}


def test_raid_command_uses_the_files_stars_and_story_stage(truth, index):
    for (game, map_name), expected in truth.items():
        by_seed = {e["seed"]: e for e in expected}
        for s in index.place(game, map_name).everything():
            e = by_seed[s.seed]
            # stage 4 in the files means 6★ unlocked, which raid bots call story progress 6
            assert raid_command(s, "$") == f"$ra {e['seed']} {e['stars']} {e['stage'] + 2}"
