"""The seed pack: chunking, uploading only what changed, the bucket, and the capped cache."""

import json

import pytest

from seedbot.pack import CHUNK_DIR, POINTER, LocalStorage, PackBuilder, PackReader, PackStore, bucket_from_env
from seedbot.sources import LocalInput
from tests.test_seedbot import raid, seed_file


def many_raids(n, species=("Tinkaton", "Pikachu", "Gholdengo"), start=0):
    return [
        raid(seed=f"{start + i:08X}", species=species[i % len(species)],
             tera_type=("Fairy", "Steel")[i % 2], shiny="Yes" if i % 7 == 0 else "No")
        for i in range(n)
    ]


def build(tmp_path, n=300, chunk_rows=40):
    data = tmp_path / "data"
    (data / "mints").mkdir(parents=True)
    (data / "mints" / "scarlet paldea 8 mints.json").write_text(seed_file(seeds=many_raids(n)), encoding="utf-8")
    store = PackStore(data, legacy_dir=tmp_path / "nothing", chunk_rows=chunk_rows)
    store.refresh()
    return store


def test_big_lists_are_split_into_small_chunks(tmp_path):
    store = build(tmp_path, n=300, chunk_rows=40)
    pointer = json.loads((tmp_path / "data" / ".pack" / POINTER).read_text())
    assert pointer["raids"] == 300 and pointer["chunks"] == 8
    place = store.current().place("Scarlet", "Paldea")
    assert place.count == 300
    pikachu = place.by_species(["Pikachu"])
    assert pikachu.count == 100
    seeds = [s.seed for s in pikachu]
    assert len(set(seeds)) == 100 and all(s.pokemon == "Pikachu" for s in pikachu)
    assert [pikachu.get(i).seed for i in range(100)] == seeds  # paging walks across chunks in order
    with pytest.raises(IndexError):
        pikachu.get(100)
    assert pikachu.narrow(shiny=True).count == sum(1 for i in range(300) if i % 3 == 1 and i % 7 == 0)


def test_counts_come_from_the_catalog_without_downloading_chunks(tmp_path):
    store = build(tmp_path)
    catalog = store.current()
    opened = []
    real = catalog.chunk_path
    catalog.chunk_path = lambda name: opened.append(name) or real(name)
    place = catalog.place("Scarlet", "Paldea")
    assert place.by_species(["Tinkaton"]).narrow(tera="Fairy").count == 50
    assert place.by_category("mints", "Adamant Mint").narrow(tera="Steel").count == 150
    assert place.reward_items("mints")[0] == ("Adamant Mint", 300)
    assert opened == []
    place.by_species(["Tinkaton"]).get(0)
    assert len(opened) == 1  # one page = one chunk


def test_republishing_only_uploads_changed_chunks_and_tidies_old_ones(tmp_path):
    store = build(tmp_path, n=300, chunk_rows=40)
    pack = LocalStorage(tmp_path / "data" / ".pack")
    first = {k for k in pack.keys() if k.startswith(CHUNK_DIR)}
    first_catalog = json.loads(pack.get_bytes(POINTER))["catalog"]

    # Same seeds again: nothing is re-read, nothing new goes up, the pointer doesn't move.
    again = store.builder.update(store.inputs())
    assert (again.files_read, again.uploaded, again.deleted, again.changed) == (0, 0, 0, False)

    # Add a file: the old chunks stay, new ones are added, the old catalog is kept as "previous".
    path = tmp_path / "data" / "mints" / "violet paldea 8 mints.json"
    path.write_text(seed_file(game="Violet", seeds=many_raids(50, start=1000)), encoding="utf-8")
    assert store.refresh() is True
    second = {k for k in pack.keys() if k.startswith(CHUNK_DIR)}
    assert first < second
    pointer = json.loads(pack.get_bytes(POINTER))
    assert pointer["previous"] == first_catalog and pointer["raids"] == 350

    # Remove both files: the oldest catalog goes; chunks stay while the previous catalog still uses them.
    for p in (tmp_path / "data" / "mints").glob("*.json"):
        p.unlink()
    store.refresh()
    assert store.summary()["Scarlet"]["Paldea"] == 0
    assert first_catalog not in pack.keys()
    assert first <= pack.keys()

    # One more publish and nothing uses them any more, so they're deleted.
    path.write_text(seed_file(game="Violet", seeds=many_raids(5, start=5000)), encoding="utf-8")
    store.refresh()
    assert not first & pack.keys()


def test_reader_cache_stays_under_its_cap(tmp_path):
    store = build(tmp_path, n=400, chunk_rows=40)
    source = LocalStorage(tmp_path / "data" / ".pack")

    class Remote(LocalStorage):  # behaves like a bucket: no local paths, so chunks get downloaded
        def local_path(self, key):
            return None

    one_chunk = max(p.stat().st_size for p in (tmp_path / "data" / ".pack" / "chunks").glob("*.sqlite"))
    reader = PackReader(Remote(source.root), tmp_path / "cache", cache_bytes=2 * one_chunk)
    assert reader.refresh() is True and reader.refresh() is False
    place = reader.catalog.place("Scarlet", "Paldea")
    everything = place.everything()
    for i in range(0, everything.count, 37):
        assert everything.get(i).pokemon
        assert reader.cache.size() <= 2 * one_chunk
    assert {s.seed for s in everything} == {s.seed for s in store.current().place("Scarlet", "Paldea").everything()}


def test_bucket_settings_follow_railway_names():
    assert bucket_from_env({}) is None
    pytest.importorskip("boto3")
    bucket = bucket_from_env({
        "BUCKET": "seeds-abc", "ACCESS_KEY_ID": "k", "SECRET_ACCESS_KEY": "s",
        "REGION": "auto", "ENDPOINT": "https://storage.example",
    })
    assert bucket.bucket == "seeds-abc" and bucket.prefix == "seed-pack/"
    assert bucket.client.meta.endpoint_url == "https://storage.example"


def test_works_through_an_s3_bucket(tmp_path, monkeypatch):
    moto = pytest.importorskip("moto")
    import boto3

    for name, value in {"AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with moto.mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="seeds")
        env = {"SEED_BUCKET": "seeds", "SEED_BUCKET_REGION": "us-east-1", "SEED_BUCKET_PREFIX": "test"}
        local = build(tmp_path, n=200, chunk_rows=50)
        importer = PackBuilder(tmp_path / "import-work", bucket_from_env(env), chunk_rows=50)
        report = importer.update([LocalInput(tmp_path / "data")])
        assert report.raids == 200 and report.chunks == 4 and report.uploaded == 5

        bot = PackStore(tmp_path / "unused", bucket=bucket_from_env(env), work_dir=tmp_path / "bot")
        assert bot.refresh() is True
        place = bot.current().place("Scarlet", "Paldea")
        assert place.count == 200
        assert {s.seed for s in place.by_species(["Gholdengo"])} == {
            s.seed for s in local.current().place("Scarlet", "Paldea").by_species(["Gholdengo"])
        }
        assert bot.refresh() is False
        # 67 Gholdengo at 50 raids a chunk: only the 2 chunks holding them were downloaded, not all 4
        assert len(list((tmp_path / "bot" / ".cache" / "chunks").glob("*.sqlite"))) == 2
