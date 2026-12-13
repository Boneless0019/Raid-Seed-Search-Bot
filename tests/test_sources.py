"""Reading zips as they download, and imports from links."""

import io
import zipfile

import pytest

from seedbot.data import category_from_path, iter_seed_file
from seedbot.pack import LocalStorage, PackBuilder, PackReader
from seedbot.sources import UrlInput, drive_file_id, iter_zip_stream
from tests.test_seedbot import raid, seed_file


class OneWay(io.RawIOBase):
    """A stream that can only be read forwards, a few bytes at a time, like a download."""

    def __init__(self, data, step=777):
        self.data = data
        self.pos = 0
        self.step = step

    def readable(self):
        return True

    def read(self, size=-1):
        size = self.step if size is None or size < 0 else min(size, self.step)
        out = self.data[self.pos:self.pos + size]
        self.pos += len(out)
        return out

    def readinto(self, buffer):
        out = self.read(len(buffer))
        buffer[:len(out)] = out
        return len(out)


FILES = {
    "shiny seeds/5 star/scarlet/scarlet paldea 5 star.json": seed_file(seeds=[raid(seed=f"{n:08X}", shiny="Yes") for n in range(300)]),
    "shiny seeds/6 star/scarlet/scralet  blueberry 6 star.json": seed_file(
        map_id=2, map_name="Blueberry (Indigo Disk)", stars=6, seeds=[raid(seed="0000BEEF")]),
    "shiny seeds/6 star/violet/violet kitakami 6 star 6iv.json": seed_file(
        game="Violet", map_id=1, map_name="Kitakami (Teal Mask)", stars=6, seeds=[raid(seed="00006161")]),
    "shiny seeds/readme.txt": "not a seed file",
}


def make_zip(streamed=False, method=zipfile.ZIP_DEFLATED, zip64=False, files=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=method) as archive:
        for name, text in (files or FILES).items():
            if streamed:  # written without knowing sizes up front: sizes come after the data
                with archive.open(name, "w", force_zip64=zip64) as handle:
                    handle.write(text.encode())
            else:
                archive.writestr(name, text)
    return buffer.getvalue()


def unseekable_zip():
    """A zip written to a pipe, like Python or phones do: every entry has a data descriptor."""

    class Pipe(io.RawIOBase):
        def __init__(self):
            self.chunks = []

        def writable(self):
            return True

        def write(self, b):
            self.chunks.append(bytes(b))
            return len(b)

        def seekable(self):
            return False

    pipe = Pipe()
    with zipfile.ZipFile(pipe, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in FILES.items():
            with archive.open(name, "w", force_zip64=True) as handle:
                handle.write(text.encode())
    return b"".join(pipe.chunks)


@pytest.mark.parametrize("data", [
    make_zip(),
    make_zip(method=zipfile.ZIP_STORED),
    make_zip(streamed=True, zip64=True),
    unseekable_zip(),
], ids=["deflated", "stored", "zip64", "data-descriptors"])
def test_zip_is_read_front_to_back(data):
    seen = {}
    for member in iter_zip_stream(OneWay(data), "shiny seeds.zip"):
        with member.open() as handle:
            seen[member.key] = sum(1 for kind, _ in iter_seed_file(handle) if kind == "raid")
    assert seen == {
        "shiny seeds.zip::shiny seeds/5 star/scarlet/scarlet paldea 5 star.json": 300,
        "shiny seeds.zip::shiny seeds/6 star/scarlet/scralet  blueberry 6 star.json": 1,
        "shiny seeds.zip::shiny seeds/6 star/violet/violet kitakami 6 star 6iv.json": 1,
    }


def test_members_can_be_skipped_or_left_half_read():
    keys = []
    for number, member in enumerate(iter_zip_stream(OneWay(make_zip()), "z")):
        keys.append(member.key)
        if number == 0:
            member.skip()
        elif number == 1:
            member.open().read(10)  # stop early: the next file must still come out right
    assert len(keys) == 3


def test_cut_off_download_is_an_error_not_a_short_list():
    data = make_zip()
    with pytest.raises(EOFError):
        for member in iter_zip_stream(OneWay(data[: len(data) // 2]), "z"):
            with member.open() as handle:
                list(iter_seed_file(handle))


def test_file_names_with_typos_and_tags():
    assert category_from_path("shiny seeds.zip::shiny seeds/6 star/scarlet/scralet  blueberry 6 star.json") == "shiny seeds"
    assert category_from_path("shiny seeds.zip::shiny seeds/6 star/violet/violet kitakami 6 star 6iv.json") == "shiny seeds 6iv"
    assert category_from_path("mints.zip::mints/5 star/violet/violet bluerberry 8 mints.json") == "mints"


def test_drive_links_and_ids():
    file_id = "1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA"
    assert drive_file_id(f"https://drive.google.com/file/d/{file_id}/view?usp=sharing") == file_id
    assert drive_file_id(f"https://drive.google.com/open?id={file_id}") == file_id
    assert drive_file_id(file_id) == file_id
    assert drive_file_id("https://example.com/seeds.zip") is None


class FakeResponse:
    def __init__(self, data, etag='"v1"', cut_at=None):
        self.body = OneWay(data if cut_at is None else data[:cut_at], step=4096)
        self.headers = {"Content-Length": str(len(data)), "ETag": etag,
                        "Content-Disposition": 'attachment; filename="shiny seeds.zip"'}

    def read(self, size=-1):
        return self.body.read(size)

    def close(self):
        pass


def test_import_from_a_link_streams_skips_unchanged_and_survives_a_broken_download(tmp_path):
    data = make_zip()
    storage = LocalStorage(tmp_path / "pack")
    builder = PackBuilder(tmp_path / "work", storage, chunk_rows=100)
    calls = []

    def opener(responses):
        def open_(url):
            calls.append(url)
            return responses.pop(0)
        return open_

    first = builder.update([UrlInput("https://drive.google.com/file/d/1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA/view",
                                     opener([FakeResponse(data)]))])
    assert (first.raids, first.files_read, first.problems) == (302, 3, 0)
    assert not list((tmp_path / "work").glob(".*.sqlite"))  # nothing left behind on disk

    reader = PackReader(storage, tmp_path / "cache", 1 << 20)
    reader.refresh()
    place = reader.catalog.place("Scarlet", "Paldea")
    assert place.categories() == [("shiny seeds", 300)] and place.shinies().count == 300
    assert reader.catalog.place("Violet", "Kitakami").categories() == [("shiny seeds 6iv", 1)]

    # Same file (same ETag): the body isn't read at all.
    again = builder.update([UrlInput("1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA", opener([FakeResponse(data)]))])
    assert (again.files_read, again.changed) == (0, False)

    # A newer upload that breaks off halfway: the seeds from last time stay published.
    broken = builder.update([UrlInput("1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA",
                                      opener([FakeResponse(data, etag='"v2"', cut_at=len(data) // 2)]))])
    assert broken.problems == 1 and broken.raids == 302


def test_changed_file_cut_off_keeps_the_old_copy(tmp_path):
    storage = LocalStorage(tmp_path / "pack")
    builder = PackBuilder(tmp_path / "work", storage, chunk_rows=100)
    builder.update([UrlInput("1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA", lambda url: FakeResponse(make_zip()))])
    changed = dict(FILES)
    changed["shiny seeds/5 star/scarlet/scarlet paldea 5 star.json"] = seed_file(
        seeds=[raid(seed=f"{n:08X}", shiny="Yes") for n in range(400)])
    newer = make_zip(files=changed)
    result = builder.update([UrlInput("1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA",
                                      lambda url: FakeResponse(newer, etag='"v2"', cut_at=len(newer) // 3))])
    assert result.problems == 1 and result.raids == 302
    result = builder.update([UrlInput("1BWPt_rqE3yg7mq4kzxQi7z6qMr6T-JGA",
                                      lambda url: FakeResponse(newer, etag='"v2"'))])
    assert result.problems == 0 and result.raids == 402
