import io
import json
import zipfile

import pytest

from seedbot.data import (
    RaidSeed,
    _Stream,
    category_from_path,
    iter_seed_file,
    normalize,
    pack_ivs,
    parse_level,
    parse_records,
    story_progress_from_stage,
    unpack_ivs,
)
from seedbot.embeds import image_file_name, sprite_slug
from seedbot.pack import PackStore
from seedbot.raid import is_compatible, pick_story_progress, raid_command


def raid(**fields):
    record = {
        "ability": "Static", "atk": 31, "def": 20, "drops": 8, "ec": "11111111", "gender": "Female",
        "height": 100, "hp": 31, "nature": "Adamant", "pid": "22222222", "scale": 128, "seed": "0000ABCD",
        "shiny": "No", "spa": 0, "spd": 31, "spe": 31, "species": "Tinkaton", "tera_type": "Fairy",
        "weight": 90, "rewards": [{"count": 1, "item_id": 1, "name": "Adamant Mint"},
                                  {"count": 2, "item_id": 1, "name": "Adamant Mint"},
                                  {"count": 5, "item_id": 2, "name": "Material"}],
    }
    record.update(fields)
    return record


def seed_file(game="Scarlet", map_id=0, map_name="Paldea", stars=5, stage=4, seeds=()):
    meta = {"event_id": -1, "event_name": "", "game": game, "map_id": map_id, "map_name": map_name,
            "raid_boost": 0, "stage": stage, "stars": stars}
    return json.dumps({"meta": meta, "seeds": list(seeds)})


# ---- small pieces ----------------------------------------------------------------


def test_parse_level_and_names():
    assert parse_level("5 Stars") == 5
    assert parse_level(6) == 6
    assert parse_level("Event") is None
    assert normalize("Iron  Valiant") == "ironvaliant"


def test_story_progress_from_stage():
    assert story_progress_from_stage(4) == 6  # stage 4 in raid tools = 6★ unlocked
    assert story_progress_from_stage(0) == 2
    assert story_progress_from_stage(9) is None


def test_category_from_path():
    assert category_from_path("mints.zip::mints/5 star/scarlet/scarlet paldea 8 mints.json") == "mints"
    assert category_from_path("bottle caps/6 star/violet/violet kitakami 3 bottle caps.json") == "bottle caps"
    assert category_from_path("herba seeds/violet bluerberry 2 herba.json") == "herba"
    assert category_from_path("shiny seeds/5 star/scarlet/scarlet paldea.json") == "shiny seeds"
    assert category_from_path("Scarlet/paldea.json") == ""


def test_ivs_round_trip():
    stats = {"HP": 31, "Atk": 0, "Def": 15, "SpA": 31, "SpD": 1, "Spe": 30}
    assert unpack_ivs(pack_ivs(stats)) == {k: str(v) for k, v in stats.items()}
    assert unpack_ivs(pack_ivs({"HP": "31"})) == {"HP": "31"}


@pytest.mark.parametrize("chunk", [1, 7, 64, 1 << 20])
def test_streaming_reads_meta_and_seeds_in_any_chunk_size(chunk, monkeypatch):
    text = seed_file(seeds=[raid(seed="00000001", hp=7), raid(seed="00000002")])
    monkeypatch.setattr(_Stream, "__init__", _small_stream(chunk))
    items = list(iter_seed_file(io.StringIO(text)))
    assert items[0][0] == "meta" and items[0][1]["stars"] == 5
    assert [v["seed"] for k, v in items if k == "raid"] == ["00000001", "00000002"]
    assert items[1][1]["hp"] == 7


def _small_stream(chunk):
    original = _Stream.__init__

    def init(self, handle, chunk_size=chunk):
        original(self, handle, chunk)

    return init


def test_streaming_rejects_broken_files():
    with pytest.raises(ValueError):
        list(iter_seed_file(io.StringIO('{"meta": {}, "seeds": [{"seed": "1"}')))
    with pytest.raises(ValueError):
        list(iter_seed_file(io.StringIO("")))


# ---- raid command ------------------------------------------------------------------


def test_raid_command_is_always_accepted_by_raid_bot():
    for level in range(1, 8):
        for reward in ("1 Star Shiny", "Ability Patch"):
            seed = RaidSeed(pokemon="X", seed="1", rewards=((reward, 1),), stars=level)
            progress = pick_story_progress(seed)
            assert progress is not None and is_compatible(level, progress), (level, reward)


def test_raid_command_uses_the_files_story_stage():
    assert raid_command(RaidSeed(pokemon="X", seed="0000ABCD", stars=5, story_progress=6)) == "$ra 0000ABCD 5 6"
    assert raid_command(RaidSeed(pokemon="X", seed="1", stars=6, story_progress=5), "!") == "!ra 1 6 6"
    assert raid_command(RaidSeed(pokemon="X", seed="1", stars=4, story_progress=3)) == "$ra 1 4 5"
    assert raid_command(RaidSeed(pokemon="X", seed="1")) is None


# ---- the store, on small files in the real format --------------------------------------


def make_store(tmp_path, files, **kwargs):
    data = tmp_path / "data"
    for name, text in files.items():
        path = data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return PackStore(data, legacy_dir=tmp_path / "nothing", **kwargs)


def test_store_reads_real_format(tmp_path):
    store = make_store(tmp_path, {
        "mints/5 star/scarlet/scarlet paldea 8 mints.json": seed_file(seeds=[
            raid(seed="0000ABCD"), raid(seed="0000ABCE", species="Pikachu", tera_type="Electric", shiny="Yes"),
        ]),
        "mints/6 star/violet/violet bluerberry 9 mints.json": seed_file(
            game="Violet", map_id=2, map_name="Blueberry (Indigo Disk)", stars=6, seeds=[raid(seed="00001234")]),
    })
    assert store.refresh() is True
    assert store.summary()["Scarlet"]["Paldea"] == 2
    assert store.summary()["Violet"]["Blueberry"] == 1

    place = store.current().place("Scarlet", "Paldea")
    got = place.by_species(place.match_species("tinka")).get(0)
    assert got.seed == "0000ABCD" and got.stars == 5 and got.story_progress == 6
    assert got.tera == "Fairy" and not got.shiny and got.category == "mints"
    assert got.stats == {"HP": "31", "Atk": "31", "Def": "20", "SpA": "0", "SpD": "31", "Spe": "31"}
    assert got.info == {"Ability": "Static", "Nature": "Adamant", "Gender": "Female"}
    assert got.rewards == (("Adamant Mint", 3), ("Material", 5))
    assert raid_command(got) == "$ra 0000ABCD 5 6"
    assert place.shinies().count == 1 and place.shinies().random().pokemon == "Pikachu"
    assert store.refresh() is False  # nothing changed, nothing re-read


def test_store_reads_zips_and_notices_changes(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    with zipfile.ZipFile(data / "mints.zip", "w") as archive:
        archive.writestr("mints/5 star/scarlet/scarlet kitakami 8 mints.json",
                         seed_file(map_id=1, map_name="Kitakami (Teal Mask)", seeds=[raid()]))
    store = PackStore(data, legacy_dir=tmp_path / "nothing")
    store.refresh()
    assert store.summary()["Scarlet"]["Kitakami"] == 1
    (data / "mints.zip").unlink()
    assert store.refresh() is True
    assert store.summary()["Scarlet"]["Kitakami"] == 0


def test_cap_keeps_only_some_raids_per_pokemon_tera_and_shiny(tmp_path):
    seeds = [raid(seed=f"{n:08X}") for n in range(5)] + [raid(seed="000000FF", tera_type="Steel")]
    store = make_store(tmp_path, {"mints/scarlet paldea 8 mints.json": seed_file(seeds=seeds)}, max_per_combo=2)
    store.refresh()
    place = store.current().place("Scarlet", "Paldea")
    tinkaton = place.by_species(["Tinkaton"])
    assert tinkaton.narrow(tera="Fairy").count == 2
    assert tinkaton.narrow(tera="Steel").count == 1


def test_bad_file_is_reported_not_fatal(tmp_path):
    store = make_store(tmp_path, {
        "mints/scarlet paldea 8 mints.json": seed_file(seeds=[raid()]),
        "mints/scarlet kitakami 8 mints.json": '{"meta": {"game": "Scarlet"}, "seeds": [{"seed": ',
    })
    store.refresh()
    reports = {r.key: r for r in store.files()}
    assert reports["mints/scarlet paldea 8 mints.json"].raids == 1
    assert reports["mints/scarlet kitakami 8 mints.json"].error


def test_old_flat_lists_still_work(tmp_path):
    old = [{"Pokemon": "Pikachu", "Tera": "Electric", "IsShiny": "yes", "HP": 31, "Seed": "1A2B3C4D",
            "Rewards": "Ability Patch", "Difficulty": "5 Stars"}]
    (tmp_path / "Violet").mkdir()
    (tmp_path / "Violet" / "kitakami.json").write_text(json.dumps(old), encoding="utf-8")
    store = PackStore(tmp_path / "data", legacy_dir=tmp_path)
    store.refresh()
    seed = store.current().place("Violet", "Kitakami").everything().get(0)
    assert (seed.pokemon, seed.shiny, seed.stars, seed.rewards) == ("Pikachu", True, 5, (("Ability Patch", 1),))
    assert raid_command(seed) == "$ra 1A2B3C4D 5 5"


def test_parse_records_for_csv():
    rows = [{"species": "Pikachu", "seed": "1A2B3C4D", "shiny": "Yes"}, {"species": "", "seed": "x"}]
    assert [r.pokemon for r in parse_records(rows)] == ["Pikachu"]


def test_image_names():
    assert sprite_slug("Iron Valiant") == "iron-valiant"
    assert sprite_slug("Nidoran♀") == "nidoran-f"
    assert sprite_slug("Tauros (Paldea Combat)") == "tauros"
    assert image_file_name("Mr. Mime") == "mr_mime.png"
