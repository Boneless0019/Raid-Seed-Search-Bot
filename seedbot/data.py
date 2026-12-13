"""Reading raid seed files without using much memory.

Seed files are the JSON lists that raid tools export, one per game, map and
star level, like ``scarlet paldea 8 mints.json``::

    {"meta":  {"game": "Scarlet", "map_name": "Paldea", "stars": 5, "stage": 4, ...},
     "seeds": [{"seed": "00913E97", "species": "Armarouge", "tera_type": "Dark",
                "shiny": "No", "hp": 10, ..., "rewards": [{"count": 1, "name": "Quiet Mint"}, ...]},
               ...]}

Older flat lists (``[{"Pokemon": ..., "Seed": ...}]`` in ``data/Scarlet/paldea.json``)
still work too.

A file is never loaded whole: ``iter_seed_file`` hands out one raid at a time,
reading 1 MB of text at a time, so a 1 GB file needs no more memory than a small
one. ``pack.py`` turns the raids into the compact pack the bot searches.
"""

from __future__ import annotations

import io
import json
import logging
import re
import sqlite3
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

log = logging.getLogger(__name__)

GAMES: Tuple[str, ...] = ("Scarlet", "Violet")
MAPS: Tuple[str, ...] = ("Paldea", "Kitakami", "Blueberry")
_MAP_WORDS = {
    "Paldea": ("paldea",),
    "Kitakami": ("kitakami", "teal"),
    "Blueberry": ("blueberry", "bluerberry", "indigo", "blue"),
}

STAT_KEYS = ("HP", "Atk", "Def", "SpA", "SpD", "Spe")
INFO_KEYS = ("Ability", "Nature", "Gender")
BODY_KEYS = ("Height", "Weight", "Scale")

CHUNK_SIZE = 1 << 20  # read seed files 1 MB at a time
BATCH_SIZE = 5000  # rows written at a time while packing
MAX_VALUE_SIZE = 64 << 20  # one raid entry bigger than this means the file is broken
SEED_LIST_KEYS = ("seeds", "raids", "data")

_TRUE_WORDS = {"yes", "y", "true", "1", "shiny", "square", "star", "★", "☆"}
_REWARD = struct.Struct("<HB")  # (item name id, count) pairs


class DataInvalid(Exception):
    """Raised when a seed file exists but can't be read."""

    def __init__(self, path: object, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


# ---- small helpers -------------------------------------------------------------


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def parse_shiny(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return _text(value).lower() in _TRUE_WORDS


def parse_level(difficulty: object) -> Optional[int]:
    """Turn 5, '5 Stars', '5★' or 'Level 5' into 5. Returns None if there's no 1-7 number."""
    match = re.search(r"[1-7]", _text(difficulty))
    return int(match.group()) if match else None


def normalize(text: str) -> str:
    """Lowercase letters and digits only, so 'Iron  Valiant' matches 'iron valiant'."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _first(record: dict, *keys: str) -> object:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    lowered = {str(k).lower(): v for k, v in record.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value not in (None, ""):
            return value
    return None


def _int_or_text(value: object) -> object:
    """Store numbers as numbers (small on disk) and anything else as text."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = _text(value)
    return int(text) if re.fullmatch(r"-?\d{1,18}", text) else text


def map_from_text(text: str) -> Optional[str]:
    lowered = (text or "").lower()
    for name, words in _MAP_WORDS.items():
        if any(word in lowered for word in words):
            return name
    return None


_GAME_WORDS = {
    "Scarlet": ("scarlet", "scralet", "scarlett", "sacrlet", "scarlt"),
    "Violet": ("violet", "voilet", "violett", "vilet"),
}


def game_from_text(text: str) -> Optional[str]:
    lowered = (text or "").lower()
    for game, words in _GAME_WORDS.items():
        if any(word in lowered for word in words):
            return game
    return None


def story_progress_from_stage(stage: object) -> Optional[int]:
    """Raid tools count progress 0-4 (4 = 6★ unlocked); raid bots count 2-6."""
    try:
        value = int(_text(stage))
    except ValueError:
        return None
    return value + 2 if 0 <= value <= 4 else None


# ---- one raid ------------------------------------------------------------------


@dataclass(frozen=True)
class RaidSeed:
    pokemon: str
    seed: str
    tera: str = ""
    shiny: bool = False
    stars: Optional[int] = None
    story_progress: Optional[int] = None
    rewards: Tuple[Tuple[str, int], ...] = ()
    category: str = ""
    game: str = ""
    map_name: str = ""
    drops: Optional[int] = None
    stats: Dict[str, str] = field(default_factory=dict)
    info: Dict[str, str] = field(default_factory=dict)
    body: Dict[str, str] = field(default_factory=dict)

    @property
    def level(self) -> Optional[int]:
        return self.stars

    @property
    def difficulty(self) -> str:
        return f"{self.stars}★" if self.stars else ""

    @property
    def rewards_text(self) -> str:
        return ", ".join(f"{name} ×{count}" if count != 1 else name for name, count in self.rewards)


@dataclass
class FileInfo:
    """What a seed file says about all of its raids (from its meta block or its name)."""

    key: str
    game: Optional[str] = None
    map_name: Optional[str] = None
    stars: Optional[int] = None
    story_progress: Optional[int] = None
    category: str = ""

    @classmethod
    def from_path(cls, key: str) -> "FileInfo":
        text = key.replace("\\", "/")
        stars = re.search(r"([1-7])\s*(?:star|★)", text, re.I)
        return cls(
            key=key,
            game=game_from_text(text),
            map_name=map_from_text(text),
            stars=int(stars.group(1)) if stars else None,
            category=category_from_path(text),
        )

    def apply_meta(self, meta: object) -> None:
        if not isinstance(meta, dict):
            return
        self.game = game_from_text(_text(meta.get("game"))) or self.game
        map_id = meta.get("map_id")
        if isinstance(map_id, int) and 0 <= map_id < len(MAPS):
            self.map_name = MAPS[map_id]
        else:
            self.map_name = map_from_text(_text(meta.get("map_name"))) or self.map_name
        self.stars = parse_level(meta.get("stars")) or self.stars
        progress = story_progress_from_stage(meta.get("stage"))
        if progress is not None:
            self.story_progress = progress


def category_from_path(path: str) -> str:
    """'mints/5 star/scarlet/scarlet paldea 8 mints.json' -> 'mints'.

    'shiny seeds/6 star/violet/violet kitakami 6 star 6iv.json' -> 'shiny seeds 6iv' (a name
    left with only tags like '6iv' takes the folder's name in front).
    """
    outer, _, inner = path.replace("\\", "/").rpartition("::")
    parts = [p for p in inner.split("/") if p]
    if outer:
        parts = [p for p in outer.split("/") if p] + parts
    if not parts:
        return ""
    stem = re.sub(r"\.json$", "", parts[-1], flags=re.I)
    words = []
    for word in re.split(r"[\s_\-]+", stem.lower()):
        if not word or word.isdigit() or word in ("star", "stars", "★"):
            continue
        if game_from_text(word) or map_from_text(word):
            continue
        words.append(word)
    if words and not all(any(ch.isdigit() for ch in w) for w in words):
        return " ".join(words)
    # Nothing (or only tags like "6iv") left in the file name: use the nearest folder
    # that isn't just a game, map or star folder.
    for folder in reversed(parts[:-1]):
        cleaned = re.sub(r"\.zip$", "", folder, flags=re.I).strip().lower()
        if cleaned in ("data",) or game_from_text(cleaned) or map_from_text(cleaned):
            continue
        if re.fullmatch(r"\d\s*stars?", cleaned):
            continue
        return " ".join([cleaned, *words])
    return " ".join(words)


def _rewards(value: object) -> List[Tuple[str, int]]:
    """Add up a raid's drops: [{'name': 'Quiet Mint', 'count': 1}, ...] -> [('Quiet Mint', 3), ...]."""
    totals: Dict[str, int] = {}
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                name = _text(item.get("name") or item.get("Name") or item.get("item"))
                try:
                    count = int(item.get("count", item.get("Count", 1)) or 1)
                except (TypeError, ValueError):
                    count = 1
            else:
                name, count = _text(item), 1
            if name:
                totals[name] = totals.get(name, 0) + count
    else:
        name = _text(value)
        if name:
            totals[name] = 1
    return list(totals.items())


@dataclass
class ParsedRaid:
    """One raid, ready to be written to the index."""

    pokemon: str
    seed: object
    tera: str
    shiny: bool
    stars: Optional[int]
    story_progress: Optional[int]
    stats: Dict[str, object]
    info: Dict[str, str]
    body: Dict[str, object]
    drops: Optional[int]
    rewards: List[Tuple[str, int]]


def parse_raid(record: object, file: Optional[FileInfo] = None) -> ParsedRaid:
    if not isinstance(record, dict):
        raise ValueError("entry is not an object")
    pokemon = _text(_first(record, "species", "Pokemon", "Pokémon"))
    seed_text = _text(_first(record, "seed"))
    if not pokemon:
        raise ValueError("missing species")
    if not seed_text:
        raise ValueError("missing seed")
    seed: object = int(seed_text, 16) if re.fullmatch(r"(0x)?[0-9A-Fa-f]{1,8}", seed_text) else seed_text

    stars = parse_level(_first(record, "stars", "Difficulty", "Level"))
    progress: Optional[int] = None
    raw_progress = _first(record, "StoryProgress", "Story Progress", "Progress")
    if raw_progress is not None:
        try:
            progress = int(_text(raw_progress))
        except ValueError:
            progress = None
    elif _first(record, "stage") is not None:
        progress = story_progress_from_stage(_first(record, "stage"))
    if file is not None:
        stars = stars or file.stars
        progress = progress if progress is not None else file.story_progress

    drops = _first(record, "drops")
    return ParsedRaid(
        pokemon=pokemon,
        seed=seed,
        tera=_text(_first(record, "tera_type", "Tera", "TeraType", "Tera Type")).title(),
        shiny=parse_shiny(_first(record, "shiny", "IsShiny")),
        stars=stars,
        story_progress=progress,
        stats={k: _int_or_text(_first(record, k)) for k in STAT_KEYS if _first(record, k) is not None},
        info={k: _text(_first(record, k)) for k in INFO_KEYS if _first(record, k) is not None},
        body={k: _int_or_text(_first(record, k)) for k in BODY_KEYS if _first(record, k) is not None},
        drops=int(drops) if isinstance(drops, int) else None,
        rewards=_rewards(_first(record, "rewards", "Reward")),
    )


# ---- reading big files a piece at a time ------------------------------------------


class _Stream:
    """Pulls JSON values out of a text file one at a time, reading 1 MB at a time."""

    def __init__(self, handle: io.TextIOBase, chunk_size: int = CHUNK_SIZE):
        self.handle = handle
        self.chunk_size = chunk_size
        self.buffer = ""
        self.pos = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def fill(self) -> bool:
        if self.eof:
            return False
        chunk = self.handle.read(self.chunk_size)
        if not chunk:
            self.eof = True
            return False
        self.buffer = self.buffer[self.pos:] + chunk
        self.pos = 0
        return True

    def peek(self) -> str:
        """Skip spaces and return the next character ('' at the end)."""
        while True:
            while self.pos < len(self.buffer) and self.buffer[self.pos] in " \t\r\n﻿":
                self.pos += 1
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if not self.fill():
                return ""

    def expect(self, char: str) -> None:
        found = self.peek()
        if found != char:
            raise ValueError(f"expected {char!r} but found {found or 'the end of the file'!r}")
        self.pos += 1

    def value(self) -> object:
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.pos)
            except json.JSONDecodeError as exc:
                # Maybe the value just continues in the next chunk.
                if len(self.buffer) - self.pos > MAX_VALUE_SIZE or not self.fill():
                    raise ValueError(f"broken JSON: {exc.msg}") from exc
                continue
            # A number at the very end of the buffer could be cut short.
            if end == len(self.buffer) and not self.eof and self.fill():
                continue
            self.pos = end
            return value

    def items(self) -> Iterator[object]:
        """The values of a list, one by one (the next character must be '[')."""
        self.expect("[")
        if self.peek() == "]":
            self.pos += 1
            return
        while True:
            yield self.value()
            char = self.peek()
            self.pos += 1
            if char == ",":
                continue
            if char == "]":
                return
            raise ValueError(f"expected , or ] but found {char or 'the end of the file'!r}")


def iter_seed_file(handle: io.TextIOBase) -> Iterator[Tuple[str, object]]:
    """Yield ('meta', {...}) and ('raid', {...}) pairs from a seed file without loading it whole."""
    stream = _Stream(handle)
    first = stream.peek()
    if first == "[":
        for item in stream.items():
            yield "raid", item
        return
    if first != "{":
        raise ValueError("the file doesn't start with [ or {" if first else "the file is empty")
    stream.expect("{")
    if stream.peek() == "}":
        return
    while True:
        key = stream.value()
        stream.expect(":")
        if stream.peek() == "[":
            if str(key).lower() in SEED_LIST_KEYS:
                for item in stream.items():
                    yield "raid", item
            else:
                for _ in stream.items():  # some other list: skip it without keeping it
                    pass
        else:
            value = stream.value()
            if str(key).lower() == "meta":
                yield "meta", value
        char = stream.peek()
        stream.pos += 1
        if char == ",":
            continue
        if char == "}":
            return
        raise ValueError(f"expected , or }} but found {char or 'the end of the file'!r}")


# ---- compact storage of one raid -----------------------------------------------

_RAID_COLUMNS = (
    "id, file, game, map, stars, story_progress, category, species, tera, shiny, seed, ivs, "
    "nature, ability, gender, height, weight, scale, drops, rewards"
)


def pack_ivs(stats: Dict[str, object]) -> object:
    """Six 0-31 IVs fit in one 30-bit number; anything else is kept as short JSON."""
    if not stats:
        return None
    values = [stats.get(k) for k in STAT_KEYS]
    if all(isinstance(v, int) and 0 <= v <= 31 for v in values):
        packed = 0
        for v in values:
            packed = packed * 32 + int(v)  # type: ignore[arg-type]
        return packed
    return json.dumps({k: v for k, v in stats.items()}, separators=(",", ":"))


def unpack_ivs(value: object) -> Dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, int):
        out = {}
        for key in reversed(STAT_KEYS):
            out[key] = str(value % 32)
            value //= 32
        return {k: out[k] for k in STAT_KEYS}
    try:
        return {k: str(v) for k, v in json.loads(str(value)).items()}
    except (ValueError, AttributeError):
        return {}


def _item_counts(blob: Optional[bytes]) -> Iterator[Tuple[int, int]]:
    if blob:
        yield from _REWARD.iter_unpack(blob)


def _sql_item_count(blob: Optional[bytes], item_id: int) -> int:
    for name_id, count in _item_counts(blob):
        if name_id == item_id:
            return count
    return 0


def _connect(path: Path, readonly: bool = True) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.execute("PRAGMA cache_size = -4096")  # at most ~4 MB of cache per connection
    conn.create_function("item_count", 2, _sql_item_count, deterministic=True)
    return conn


# ---- reports -------------------------------------------------------------------


@dataclass
class FileReport:
    key: str
    game: Optional[str]
    map_name: Optional[str]
    stars: Optional[int]
    category: str
    raids: int
    skipped: int
    capped: int
    error: Optional[str]


def parse_records(raw: object, source: str = "seed file") -> List[ParsedRaid]:
    """Parse a list that's already in memory (used for small CSV conversions)."""
    if isinstance(raw, dict):
        for key in SEED_LIST_KEYS:
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
    if not isinstance(raw, list):
        raise ValueError("expected a list of raids")
    out = []
    for number, record in enumerate(raw):
        try:
            out.append(parse_raid(record))
        except ValueError as exc:
            log.warning("Skipping entry %d in %s: %s", number, source, exc)
    return out
