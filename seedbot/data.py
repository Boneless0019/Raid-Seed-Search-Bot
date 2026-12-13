"""Loading and searching the raid seed files.

Seed data lives in one JSON file per game and map, for example
``data/Scarlet/paldea.json``. Each file is a list of raids; see the README for
the fields. Files are re-read automatically when they change on disk, so you
can drop in new seed lists without restarting the bot.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

GAMES: Tuple[str, ...] = ("Scarlet", "Violet")
MAPS: Dict[str, str] = {
    "Paldea": "paldea.json",
    "Kitakami": "kitakami.json",
    "Blueberry": "blueberry.json",
}

STAT_KEYS = ("HP", "Atk", "Def", "SpA", "SpD", "Spe")
INFO_KEYS = ("Ability", "Nature", "Gender", "Tera")
BODY_KEYS = ("Height", "Weight", "Scale")

_TRUE_WORDS = {"yes", "y", "true", "1", "shiny", "square", "star", "★", "☆"}


class DataMissing(Exception):
    """Raised when no seed file exists for a game and map."""

    def __init__(self, game: str, map_name: str, looked_in: Sequence[Path]):
        self.game = game
        self.map_name = map_name
        self.looked_in = list(looked_in)
        super().__init__(f"No seed data for {game} / {map_name}")


class DataInvalid(Exception):
    """Raised when a seed file exists but can't be read."""

    def __init__(self, path: Path, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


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


def parse_level(difficulty: str) -> Optional[int]:
    """Turn '5 Stars', '5★', '5' or 'Level 5' into 5. Returns None if no 1-7 number."""
    match = re.search(r"[1-7]", difficulty or "")
    return int(match.group()) if match else None


def _first(record: dict, *keys: str) -> object:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    # Fall back to a case-insensitive match so "pokemon" or "SEED" also work.
    lowered = {str(k).lower(): v for k, v in record.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value not in (None, ""):
            return value
    return None


@dataclass(frozen=True)
class RaidSeed:
    pokemon: str
    seed: str
    tera: str = ""
    shiny: bool = False
    rewards: str = ""
    difficulty: str = ""
    story_progress: Optional[int] = None
    stats: Dict[str, str] = field(default_factory=dict)
    info: Dict[str, str] = field(default_factory=dict)
    body: Dict[str, str] = field(default_factory=dict)

    @property
    def level(self) -> Optional[int]:
        return parse_level(self.difficulty)

    @classmethod
    def from_record(cls, record: dict) -> "RaidSeed":
        if not isinstance(record, dict):
            raise ValueError("entry is not an object")
        pokemon = _text(_first(record, "Pokemon", "Pokémon", "Species"))
        seed = _text(_first(record, "Seed"))
        if not pokemon:
            raise ValueError("missing 'Pokemon'")
        if not seed:
            raise ValueError("missing 'Seed'")
        progress = _first(record, "StoryProgress", "Story Progress", "Progress")
        try:
            story_progress = int(_text(progress)) if progress is not None else None
        except ValueError:
            story_progress = None
        tera = _text(_first(record, "Tera", "TeraType", "Tera Type")).title()
        return cls(
            pokemon=pokemon,
            seed=seed,
            tera=tera,
            shiny=parse_shiny(_first(record, "IsShiny", "Shiny")),
            rewards=_text(_first(record, "Rewards", "Reward")),
            difficulty=_text(_first(record, "Difficulty", "Stars", "Level")),
            story_progress=story_progress,
            stats={k: _text(_first(record, k)) for k in STAT_KEYS if _first(record, k) is not None},
            info={
                k: (tera if k == "Tera" else _text(_first(record, k)))
                for k in INFO_KEYS
                if _first(record, k) is not None or (k == "Tera" and tera)
            },
            body={k: _text(_first(record, k)) for k in BODY_KEYS if _first(record, k) is not None},
        )


def parse_records(raw: object, source: str = "seed file") -> List[RaidSeed]:
    if isinstance(raw, dict):
        # Allow {"raids": [...]} or {"seeds": [...]} wrappers.
        for key in ("raids", "seeds", "data"):
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
    if not isinstance(raw, list):
        raise ValueError("expected a list of raids")
    seeds: List[RaidSeed] = []
    skipped = 0
    for index, record in enumerate(raw):
        try:
            seeds.append(RaidSeed.from_record(record))
        except ValueError as exc:
            skipped += 1
            if skipped <= 5:
                log.warning("Skipping entry %d in %s: %s", index, source, exc)
    if skipped:
        log.warning("Skipped %d bad entr%s in %s", skipped, "y" if skipped == 1 else "ies", source)
    return seeds


class SeedStore:
    """Finds, loads and caches seed files."""

    def __init__(self, data_dir: Path, legacy_dir: Optional[Path] = None):
        self.data_dir = Path(data_dir)
        self.legacy_dir = Path(legacy_dir) if legacy_dir else None
        self._cache: Dict[Path, Tuple[float, List[RaidSeed]]] = {}

    def candidates(self, game: str, map_name: str) -> List[Path]:
        file_name = MAPS[map_name]
        roots = [self.data_dir]
        if self.legacy_dir and self.legacy_dir != self.data_dir:
            roots.append(self.legacy_dir)  # old layout: Scarlet/paldea.json next to bot.py
        paths = []
        for root in roots:
            for folder in (game, game.lower()):
                paths.append(root / folder / file_name)
        return paths

    def path_for(self, game: str, map_name: str) -> Optional[Path]:
        for path in self.candidates(game, map_name):
            if path.is_file():
                return path
        return None

    def load(self, game: str, map_name: str) -> List[RaidSeed]:
        if game not in GAMES or map_name not in MAPS:
            raise ValueError(f"Unknown game or map: {game} / {map_name}")
        path = self.path_for(game, map_name)
        if path is None:
            raise DataMissing(game, map_name, self.candidates(game, map_name))
        mtime = path.stat().st_mtime
        cached = self._cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
            seeds = parse_records(raw, source=str(path))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise DataInvalid(path, str(exc)) from exc
        self._cache[path] = (mtime, seeds)
        log.info("Loaded %d raids from %s", len(seeds), path)
        return seeds

    def summary(self) -> Dict[str, Dict[str, Optional[int]]]:
        """{game: {map: raid count or None if missing/unreadable}}."""
        result: Dict[str, Dict[str, Optional[int]]] = {}
        for game in GAMES:
            result[game] = {}
            for map_name in MAPS:
                try:
                    result[game][map_name] = len(self.load(game, map_name))
                except (DataMissing, DataInvalid):
                    result[game][map_name] = None
        return result


# ---- searching -----------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def find_by_name(seeds: Iterable[RaidSeed], query: str) -> List[RaidSeed]:
    """Exact species matches first; otherwise anything containing the query."""
    wanted = _norm(query)
    if not wanted:
        return []
    seeds = list(seeds)
    exact = [s for s in seeds if _norm(s.pokemon) == wanted]
    if exact:
        return exact
    return [s for s in seeds if wanted in _norm(s.pokemon)]


def filter_seeds(
    seeds: Iterable[RaidSeed], tera: Optional[str] = None, shiny: Optional[bool] = None
) -> List[RaidSeed]:
    result = []
    for s in seeds:
        if tera and s.tera.lower() != tera.lower():
            continue
        if shiny is not None and s.shiny != shiny:
            continue
        result.append(s)
    return result


def reward_options(seeds: Iterable[RaidSeed]) -> List[str]:
    return sorted({s.rewards for s in seeds if s.rewards}, key=str.lower)


def find_by_reward(seeds: Iterable[RaidSeed], reward: str) -> List[RaidSeed]:
    seeds = list(seeds)
    exact = [s for s in seeds if s.rewards.lower() == reward.strip().lower()]
    if exact:
        return exact
    wanted = reward.strip().lower()
    return [s for s in seeds if wanted and wanted in s.rewards.lower()]
