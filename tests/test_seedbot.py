import json

import pytest

from seedbot.data import (
    DataInvalid,
    DataMissing,
    RaidSeed,
    SeedStore,
    filter_seeds,
    find_by_name,
    find_by_reward,
    parse_level,
    parse_records,
    reward_options,
)
from seedbot.embeds import image_file_name, sprite_slug
from seedbot.raid import is_compatible, pick_story_progress, raid_command

SAMPLE = [
    {"Pokemon": "Pikachu", "Tera": "Electric", "IsShiny": "yes", "HP": 31, "Seed": "1A2B3C4D",
     "Rewards": "Ability Patch", "Difficulty": "5 Stars", "Height": "0.4 m"},
    {"Pokemon": "Raichu", "Tera": "electric", "IsShiny": "No", "Seed": "DEADBEEF",
     "Rewards": "3 Star Shiny", "Difficulty": "3 Stars"},
    {"Pokemon": "Iron Valiant", "Tera": "Fairy", "IsShiny": True, "Seed": "00C0FFEE",
     "Rewards": "Bottle Cap", "Difficulty": "6★"},
    {"Pokemon": "", "Seed": "broken"},
]


def seeds():
    return parse_records(SAMPLE)


def test_parse_skips_bad_rows_and_normalises():
    parsed = seeds()
    assert [s.pokemon for s in parsed] == ["Pikachu", "Raichu", "Iron Valiant"]
    assert parsed[0].shiny and not parsed[1].shiny and parsed[2].shiny
    assert parsed[1].tera == "Electric"
    assert parsed[0].stats == {"HP": "31"}
    assert parsed[2].level == 6


def test_parse_level():
    assert parse_level("5 Stars") == 5
    assert parse_level("7★") == 7
    assert parse_level("Event") is None
    assert parse_level("") is None


def test_name_search_prefers_exact_match():
    assert [s.pokemon for s in find_by_name(seeds(), "pikachu")] == ["Pikachu"]
    assert [s.pokemon for s in find_by_name(seeds(), "chu")] == ["Pikachu", "Raichu"]
    assert [s.pokemon for s in find_by_name(seeds(), "iron  valiant")] == ["Iron Valiant"]
    assert find_by_name(seeds(), "   ") == []


def test_filters():
    all_seeds = seeds()
    assert len(filter_seeds(all_seeds, tera="electric")) == 2
    assert [s.pokemon for s in filter_seeds(all_seeds, tera="Electric", shiny=True)] == ["Pikachu"]
    assert len(filter_seeds(all_seeds)) == 3


def test_rewards():
    assert reward_options(seeds()) == ["3 Star Shiny", "Ability Patch", "Bottle Cap"]
    assert [s.pokemon for s in find_by_reward(seeds(), "patch")] == ["Pikachu"]


def test_raid_command_is_always_accepted_by_raid_bot():
    for level in range(1, 8):
        for reward in ("1 Star Shiny", "Ability Patch"):
            seed = RaidSeed(pokemon="X", seed="1", rewards=reward, difficulty=f"{level} Stars")
            progress = pick_story_progress(seed)
            assert progress is not None and is_compatible(level, progress), (level, reward)


def test_raid_command_keeps_original_choices_when_valid():
    pika, raichu, valiant = seeds()
    assert raid_command(pika, "$") == "$ra 1A2B3C4D 5 5"
    assert raid_command(raichu, "$") == "$ra DEADBEEF 3 3"
    # The old bot sent story progress 5 here, which the raid bot rejects for 6★.
    assert raid_command(valiant, "!") == "!ra 00C0FFEE 6 6"
    assert raid_command(RaidSeed(pokemon="X", seed="1", difficulty="Event"), "$") is None


def test_story_progress_from_data_is_used_when_valid():
    seed = RaidSeed(pokemon="X", seed="1", difficulty="4", story_progress=6)
    assert pick_story_progress(seed) == 6
    seed = RaidSeed(pokemon="X", seed="1", difficulty="4", story_progress=3)
    assert pick_story_progress(seed) == 5  # 3 doesn't allow 4★, so it falls back to one that does


def test_store_finds_new_and_old_layouts(tmp_path):
    data = tmp_path / "data"
    (data / "Scarlet").mkdir(parents=True)
    (data / "Scarlet" / "paldea.json").write_text(json.dumps(SAMPLE[:1]), encoding="utf-8")
    (tmp_path / "Violet").mkdir()
    (tmp_path / "Violet" / "kitakami.json").write_text(json.dumps(SAMPLE[1:2]), encoding="utf-8")
    (data / "Scarlet" / "blueberry.json").write_text("{not json", encoding="utf-8")

    store = SeedStore(data, legacy_dir=tmp_path)
    assert store.load("Scarlet", "Paldea")[0].pokemon == "Pikachu"
    assert store.load("Violet", "Kitakami")[0].pokemon == "Raichu"
    with pytest.raises(DataMissing):
        store.load("Violet", "Paldea")
    with pytest.raises(DataInvalid):
        store.load("Scarlet", "Blueberry")
    summary = store.summary()
    assert summary["Scarlet"]["Paldea"] == 1 and summary["Violet"]["Paldea"] is None


def test_image_names():
    assert sprite_slug("Iron Valiant") == "iron-valiant"
    assert sprite_slug("Nidoran♀") == "nidoran-f"
    assert sprite_slug("Tauros (Paldea Combat)") == "tauros"
    assert sprite_slug("Mr. Mime") == "mr-mime"
    assert image_file_name("Mr. Mime") == "mr_mime.png"
