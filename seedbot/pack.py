"""The seed pack: every seed split into small files the bot fetches one at a time.

``tools/import_seeds.py`` (or the bot itself, for a local data folder) reads the
seed files into a working index and then writes a *pack*:

* ``chunks/<hash>.sqlite``: the raids, one file per game, map, reward list and
  star level. Big lists are cut further, a few Pokémon at a time, so no chunk
  holds more than ``CHUNK_ROWS`` raids (a few MB).
* ``catalog-<hash>.sqlite``: small. Names, per-file reports, and how many raids
  each Pokémon / Tera Type / shiny / star level / reward item has in which chunk.
  Every count the menus show comes from here, without opening a chunk.
* ``current.json``: says which catalog is the live one.

The pack lives in a folder or in an S3-compatible bucket (a Railway Storage
Bucket, Cloudflare R2, Backblaze B2, AWS S3...). The bot downloads the catalog,
and fetches a chunk only when someone looks at a page of results from it. Chunks
it fetched are kept in a small disk cache with a size cap, so memory stays low no
matter how many seeds there are.

File names are content hashes, so an updated pack only uploads chunks that
changed, and a bot still reading the previous catalog keeps working while a new
one goes up.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .data import (
    BATCH_SIZE, GAMES, MAPS, _RAID_COLUMNS, _REWARD, FileInfo, FileReport, ParsedRaid, RaidSeed, _connect,
    _item_counts, iter_seed_file, normalize, pack_ivs, parse_raid, unpack_ivs,
)
from .sources import Input, LocalInput, Member, UrlInput

log = logging.getLogger(__name__)

PACK_VERSION = 1
POINTER = "current.json"
CHUNK_DIR = "chunks/"
CHUNK_ROWS = 40_000  # ~4-5 MB per chunk
_INDEX_FROM = 2_000  # chunks with more raids than this get an index for Pokémon searches

Progress = Optional[Callable[[str], None]]


# ---- where the pack is kept ----------------------------------------------------


class Storage:
    """A folder or a bucket holding pack files under short keys like ``chunks/ab12.sqlite``."""

    def keys(self, prefix: str = "") -> Set[str]:
        raise NotImplementedError

    def put_file(self, key: str, path: Path) -> None:
        raise NotImplementedError

    def get_file(self, key: str, dest: Path) -> None:
        raise NotImplementedError

    def put_bytes(self, key: str, data: bytes) -> None:
        raise NotImplementedError

    def get_bytes(self, key: str) -> Optional[bytes]:
        """None when the key doesn't exist."""
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def local_path(self, key: str) -> Optional[Path]:
        """For a folder: the file itself, so nothing needs copying."""
        return None

    def describe(self) -> str:
        raise NotImplementedError


class LocalStorage(Storage):
    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError(f"bad pack key {key!r}")
        return path

    def keys(self, prefix: str = "") -> Set[str]:
        if not self.root.is_dir():
            return set()
        return {
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file() and not p.name.startswith(".") and p.relative_to(self.root).as_posix().startswith(prefix)
        }

    def put_file(self, key: str, path: Path) -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.tmp")
        shutil.copyfile(path, tmp)
        os.replace(tmp, dest)

    def get_file(self, key: str, dest: Path) -> None:
        shutil.copyfile(self._path(key), dest)

    def put_bytes(self, key: str, data: bytes) -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)

    def get_bytes(self, key: str) -> Optional[bytes]:
        path = self._path(key)
        return path.read_bytes() if path.is_file() else None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def local_path(self, key: str) -> Optional[Path]:
        path = self._path(key)
        return path if path.is_file() else None

    def describe(self) -> str:
        return f"folder {self.root}"


class S3Storage(Storage):
    """Any S3-compatible bucket. Needs ``pip install boto3``."""

    def __init__(self, bucket: str, prefix: str = "", endpoint: str = "", region: str = "",
                 access_key: str = "", secret_key: str = "", path_style: bool = False):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise SystemExit("Using a bucket needs boto3: pip install -r requirements.txt") from exc
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        config = Config(
            s3={"addressing_style": "path" if path_style else "virtual"},
            retries={"max_attempts": 5, "mode": "standard"},
        )
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint or None,
            region_name=region or None,
            aws_access_key_id=access_key or None,
            aws_secret_access_key=secret_key or None,
            config=config,
        )

    def keys(self, prefix: str = "") -> Set[str]:
        found: Set[str] = set()
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix + prefix):
            for item in page.get("Contents", []):
                found.add(item["Key"][len(self.prefix):])
        return found

    def put_file(self, key: str, path: Path) -> None:
        self.client.upload_file(str(path), self.bucket, self.prefix + key)

    def get_file(self, key: str, dest: Path) -> None:
        self.client.download_file(self.bucket, self.prefix + key, str(dest))

    def put_bytes(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=data)

    def get_bytes(self, key: str) -> Optional[bytes]:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self.prefix + key)["Body"].read()
        except self.client.exceptions.NoSuchKey:
            return None
        except Exception as exc:  # some S3 services answer 404 without NoSuchKey
            if getattr(exc, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self.prefix + key)

    def describe(self) -> str:
        return f"bucket {self.bucket}/{self.prefix}"


def bucket_from_env(env: Optional[Dict[str, str]] = None) -> Optional[S3Storage]:
    """The bucket named by the environment, or None if no bucket is set.

    Railway's Storage Buckets give ``BUCKET``, ``ACCESS_KEY_ID``, ``SECRET_ACCESS_KEY``,
    ``REGION`` and ``ENDPOINT``; the ``SEED_`` names below win if both are set, so the
    same settings work with any other S3-compatible service.
    """
    env = dict(os.environ if env is None else env)

    def get(*names: str) -> str:
        for name in names:
            value = env.get(name, "").strip()
            if value:
                return value
        return ""

    bucket = get("SEED_BUCKET", "BUCKET")
    if not bucket:
        return None
    return S3Storage(
        bucket=bucket,
        prefix=get("SEED_BUCKET_PREFIX") or "seed-pack",
        endpoint=get("SEED_BUCKET_ENDPOINT", "ENDPOINT", "AWS_ENDPOINT_URL"),
        region=get("SEED_BUCKET_REGION", "REGION", "AWS_REGION"),
        access_key=get("SEED_BUCKET_ACCESS_KEY_ID", "ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"),
        secret_key=get("SEED_BUCKET_SECRET_ACCESS_KEY", "SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"),
        path_style=get("SEED_BUCKET_PATH_STYLE").lower() in {"1", "true", "yes", "on"},
    )


# ---- writing a pack ------------------------------------------------------------

_RAIDS_TABLE = """
CREATE TABLE raids (
    id INTEGER PRIMARY KEY, file INTEGER, game INTEGER, map INTEGER, stars INTEGER, story_progress INTEGER,
    category INTEGER, species INTEGER, tera INTEGER, shiny INTEGER, seed, ivs,
    nature INTEGER, ability INTEGER, gender INTEGER, height, weight, scale, drops INTEGER, rewards BLOB
);
"""

_MANIFEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS names (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, key TEXT NOT NULL, UNIQUE (kind, text)
);
CREATE TABLE IF NOT EXISTS inputs (name TEXT PRIMARY KEY, fingerprint TEXT);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, input TEXT, fingerprint TEXT,
    game TEXT, map TEXT, stars INTEGER, category TEXT,
    raids INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0, capped INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY, source INTEGER NOT NULL, name TEXT NOT NULL,
    game INTEGER, map INTEGER, category INTEGER, stars INTEGER, raids INTEGER, bytes INTEGER
);
CREATE TABLE IF NOT EXISTS combos (
    chunk INTEGER, game INTEGER, map INTEGER, species INTEGER, tera INTEGER, shiny INTEGER,
    stars INTEGER, category INTEGER, raids INTEGER
);
CREATE TABLE IF NOT EXISTS items (chunk INTEGER, tera INTEGER, item INTEGER, count INTEGER, raids INTEGER);
CREATE INDEX IF NOT EXISTS chunks_source ON chunks (source);
CREATE INDEX IF NOT EXISTS combos_chunk ON combos (chunk);
CREATE INDEX IF NOT EXISTS items_by_chunk ON items (chunk);
"""

_CATALOG_SCHEMA = """
CREATE TABLE info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE names (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, key TEXT NOT NULL);
CREATE TABLE files (
    key TEXT, game TEXT, map TEXT, stars INTEGER, category TEXT,
    raids INTEGER, skipped INTEGER, capped INTEGER, error TEXT
);
CREATE TABLE chunks (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, game INTEGER, map INTEGER, category INTEGER, stars INTEGER,
    raids INTEGER, bytes INTEGER
);
CREATE TABLE combos (
    chunk INTEGER, game INTEGER, map INTEGER, species INTEGER, tera INTEGER, shiny INTEGER,
    stars INTEGER, category INTEGER, raids INTEGER
);
CREATE TABLE items (chunk INTEGER, tera INTEGER, item INTEGER, count INTEGER, raids INTEGER);
"""

_CATALOG_INDEXES = """
CREATE INDEX combos_place ON combos (game, map, species);
CREATE INDEX items_chunk ON items (chunk, item);
CREATE INDEX chunks_place ON chunks (game, map, category, stars);
"""

_INSERT_RAID = (
    "INSERT INTO raids (file, game, map, stars, story_progress, category, species, tera, shiny, seed, ivs, "
    "nature, ability, gender, height, weight, scale, drops, rewards) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


@dataclass
class PackReport:
    raids: int
    chunks: int
    bytes: int
    uploaded: int
    uploaded_bytes: int
    deleted: int
    catalog: str
    changed: bool
    files_read: int = 0
    problems: int = 0


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _ChunkWriter:
    def __init__(self, folder: Path):
        handle, name = tempfile.mkstemp(suffix=".sqlite", prefix=".chunk-", dir=folder)
        os.close(handle)
        self.path = Path(name)
        self.path.unlink()
        self.conn = sqlite3.connect(str(self.path))
        self.conn.execute("PRAGMA journal_mode = OFF")
        self.conn.execute("PRAGMA synchronous = OFF")
        self.conn.executescript(_RAIDS_TABLE)
        self.rows = 0
        self.combos: Counter = Counter()
        self.items: Counter = Counter()

    def add(self, rows: List[tuple]) -> None:
        self.conn.executemany(f"INSERT INTO raids ({_RAID_COLUMNS}) VALUES ({','.join('?' * 20)})", rows)
        self.rows += len(rows)
        for row in rows:
            # columns: id, file, game, map, stars, progress, category, species, tera, shiny, ...
            self.combos[(row[7], row[8], row[9])] += 1
            for item, count in _item_counts(row[19]):
                self.items[(row[8], item, count)] += 1

    def finish(self) -> Path:
        if self.rows > _INDEX_FROM:
            self.conn.execute("CREATE INDEX raids_find ON raids (species, tera, shiny)")
        self.conn.commit()
        self.conn.execute("VACUUM")
        self.conn.close()
        return self.path


class PackBuilder:
    """Turns seed files into a pack, one file at a time, so it needs little memory or disk.

    Each seed file is read into a small temporary table, sorted, cut into chunks and
    uploaded straight away; only the chunks' counts are kept (in ``manifest.sqlite``
    in the work folder). Next time, files whose fingerprint hasn't changed are
    skipped and their chunks reused.
    """

    def __init__(self, work_dir: Path, storage: Storage, chunk_rows: int = CHUNK_ROWS, max_per_combo: int = 0):
        self.work_dir = Path(work_dir)
        self.storage = storage
        self.chunk_rows = max(1, int(chunk_rows))
        self.max_per_combo = max(0, int(max_per_combo or 0))
        self.manifest_path = self.work_dir / "manifest.sqlite"
        self._names: Dict[Tuple[str, str], int] = {}
        self._existing: Set[str] = set()
        self._up_files = self._up_bytes = 0

    @property
    def _version(self) -> str:
        return f"{PACK_VERSION}/cap={self.max_per_combo}/rows={self.chunk_rows}"

    def _open(self) -> sqlite3.Connection:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.manifest_path))
        conn.executescript(_MANIFEST_SCHEMA)
        row = conn.execute("SELECT value FROM info WHERE key = 'version'").fetchone()
        if row is not None and row[0] != self._version:
            log.info("Pack settings changed (%s -> %s); reading every file again", row[0], self._version)
            conn.close()
            self.manifest_path.unlink()
            conn = sqlite3.connect(str(self.manifest_path))
            conn.executescript(_MANIFEST_SCHEMA)
        conn.execute("INSERT OR REPLACE INTO info VALUES ('version', ?)", (self._version,))
        self._names = {(k, t): i for i, k, t in conn.execute("SELECT id, kind, text FROM names")}
        return conn

    def files(self) -> list:
        if not self.manifest_path.is_file():
            return []
        conn = _connect(self.manifest_path)
        try:
            return conn.execute(
                "SELECT key, game, map, stars, category, raids, skipped, capped, error FROM sources ORDER BY key"
            ).fetchall()
        finally:
            conn.close()

    def update(self, inputs: Sequence[Input], progress: Progress = None, publish: bool = True) -> PackReport:
        """Read new or changed seed files, drop ones that are gone, and publish the result."""

        def report(text: str) -> None:
            log.info(text)
            if progress:
                progress(text)

        conn = self._open()
        try:
            self._existing = self.storage.keys()
            self._up_files = self._up_bytes = 0
            # Chunks that vanished from storage (deleted by hand?): read their files again.
            lost = {src for src, name in conn.execute("SELECT source, name FROM chunks") if name not in self._existing}
            for source_id in lost:
                self._drop(conn, source_id)
            known = {key: (id_, fp, inp) for id_, key, fp, inp in conn.execute(
                "SELECT id, key, fingerprint, input FROM sources")}
            seen: Set[str] = set()
            read = problems = 0
            for inp in inputs:
                try:
                    if isinstance(inp, UrlInput):
                        report(f"Opening {inp.describe()}")
                        inp.connect()
                        stored = conn.execute("SELECT fingerprint FROM inputs WHERE name = ?", (inp.name,)).fetchone()
                        if inp.fingerprint and stored and stored[0] == inp.fingerprint:
                            report(f"{inp.name}: unchanged since the last import")
                            seen.update(k for k, (_i, _f, src) in known.items() if src == inp.name)
                            inp.close()
                            continue
                    for member in inp.members():
                        seen.add(member.key)
                        old = known.get(member.key)
                        if old and member.fingerprint and old[1] == member.fingerprint:
                            member.skip()
                            continue
                        read += 1
                        report(f"Reading {member.key}")
                        if self._add(conn, inp.name, member, report, replaces=old[0] if old else None):
                            problems += 1
                        conn.commit()
                    conn.execute("INSERT OR REPLACE INTO inputs VALUES (?, ?)", (inp.name, inp.fingerprint))
                except (OSError, ValueError, EOFError, zipfile.BadZipFile) as exc:
                    # The input itself failed (e.g. the download broke off): keep what it gave last time.
                    problems += 1
                    log.error("Couldn't read %s: %s", inp.describe(), exc)
                    report(f"Couldn't read {inp.describe()}: {exc}")
                    seen.update(k for k, (_i, _f, src) in known.items() if src == inp.name)
                    conn.execute("DELETE FROM inputs WHERE name = ?", (inp.name,))
                finally:
                    if isinstance(inp, UrlInput):
                        inp.close()
            for key, (source_id, _fp, _inp) in known.items():
                if key not in seen:
                    report(f"Removing {key} (no longer in the inputs)")
                    self._drop(conn, source_id)
            conn.commit()
            result = self._publish(conn, report) if publish else None
        finally:
            conn.close()
        if result is None:
            result = PackReport(0, 0, 0, 0, 0, 0, "", False)
        result.files_read, result.problems = read, problems
        return result

    # -- one seed file --

    def _name(self, conn: sqlite3.Connection, kind: str, text: str) -> int:
        key = (kind, text)
        found = self._names.get(key)
        if found is None:
            cur = conn.execute("INSERT INTO names (kind, text, key) VALUES (?, ?, ?)", (kind, text, normalize(text)))
            found = self._names[key] = int(cur.lastrowid)
        return found

    def _rewards_blob(self, conn: sqlite3.Connection, rewards: List[Tuple[str, int]]) -> Optional[bytes]:
        if not rewards:
            return None
        packed = bytearray()
        for name, count in rewards:
            name_id = self._name(conn, "item", name)
            if name_id > 0xFFFF:
                raise ValueError("too many different names in the seed files")
            packed += _REWARD.pack(name_id, max(0, min(count, 255)))
        return bytes(packed)

    def _row(self, conn: sqlite3.Connection, info: FileInfo, raid: ParsedRaid) -> tuple:
        name = lambda kind, text: self._name(conn, kind, text)  # noqa: E731
        return (
            0,
            GAMES.index(info.game),  # type: ignore[arg-type]
            MAPS.index(info.map_name),  # type: ignore[arg-type]
            raid.stars,
            raid.story_progress,
            name("category", info.category),
            name("species", raid.pokemon),
            name("tera", raid.tera),
            int(raid.shiny),
            raid.seed,
            pack_ivs(raid.stats),
            name("nature", raid.info["Nature"]) if raid.info.get("Nature") else None,
            name("ability", raid.info["Ability"]) if raid.info.get("Ability") else None,
            name("gender", raid.info["Gender"]) if raid.info.get("Gender") else None,
            raid.body.get("Height"),
            raid.body.get("Weight"),
            raid.body.get("Scale"),
            raid.drops,
            self._rewards_blob(conn, raid.rewards),
        )

    def _add(self, conn: sqlite3.Connection, input_name: str, member: Member, report: Callable[[str], None],
             replaces: Optional[int] = None) -> bool:
        """Read one seed file, upload its chunks. Returns True if the file had a problem.

        The older copy (``replaces``) is dropped only once the new one has been read in full,
        so a download that breaks off leaves the last good copy in place.
        """
        info = FileInfo.from_path(member.key)
        temp = self.work_dir / ".reading.sqlite"
        temp.unlink(missing_ok=True)
        scratch = sqlite3.connect(str(temp))
        scratch.execute("PRAGMA journal_mode = OFF")
        scratch.execute("PRAGMA synchronous = OFF")
        scratch.execute("PRAGMA cache_size = -8192")
        scratch.executescript(_RAIDS_TABLE)
        count = skipped = capped = 0
        error: Optional[str] = None
        per_combo: Counter = Counter()
        batch: List[tuple] = []
        try:
            with member.open() as handle:
                for kind, value in iter_seed_file(handle):
                    if kind == "meta":
                        info.apply_meta(value)
                        continue
                    try:
                        raid = parse_raid(value, info)
                    except ValueError as exc:
                        skipped += 1
                        if skipped <= 3:
                            log.warning("Skipping raid %d in %s: %s", count + skipped, member.key, exc)
                        continue
                    if info.game is None or info.map_name is None:
                        raise ValueError("couldn't tell which game and map this file is for")
                    row = self._row(conn, info, raid)
                    if self.max_per_combo:
                        combo = (row[5], row[3], row[6], row[7], row[8])
                        if per_combo[combo] >= self.max_per_combo:
                            capped += 1
                            continue
                        per_combo[combo] += 1
                    batch.append(row)
                    if len(batch) >= BATCH_SIZE:
                        scratch.executemany(_INSERT_RAID, batch)
                        count += len(batch)
                        batch.clear()
                        if count % (BATCH_SIZE * 20) == 0:
                            report(f"{member.key}: {count:,} raids so far")
            if batch:
                scratch.executemany(_INSERT_RAID, batch)
                count += len(batch)
            scratch.commit()
        except (OSError, ValueError, UnicodeDecodeError, zipfile.BadZipFile, EOFError, sqlite3.Error) as exc:
            error = str(exc) or exc.__class__.__name__
            count = capped = 0
            log.error("Couldn't read %s: %s", member.key, error)
            if isinstance(exc, EOFError):
                scratch.close()
                temp.unlink(missing_ok=True)
                raise  # the download broke off: the whole input failed
        if replaces is not None:
            self._drop(conn, replaces)
        cur = conn.execute(
            "INSERT INTO sources (key, input, fingerprint, game, map, stars, category, raids, skipped, capped, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (member.key, input_name, member.fingerprint, info.game, info.map_name, info.stars, info.category,
             count, skipped, capped, error),
        )
        source_id = int(cur.lastrowid)
        try:
            if error is None:
                self._cut(conn, scratch, source_id, report)
        finally:
            scratch.close()
            temp.unlink(missing_ok=True)
        return error is not None

    def _cut(self, conn: sqlite3.Connection, scratch: sqlite3.Connection, source_id: int,
             report: Callable[[str], None]) -> None:
        groups = scratch.execute(
            "SELECT game, map, category, stars FROM raids GROUP BY game, map, category, stars"
        ).fetchall()
        for game, map_, category, stars in groups:
            cursor = scratch.execute(
                f"SELECT {_RAID_COLUMNS} FROM raids WHERE game = ? AND map = ? AND category = ? AND stars IS ? "
                "ORDER BY species, tera, shiny, id",
                (game, map_, category, stars),
            )
            writer: Optional[_ChunkWriter] = None
            while True:
                rows = cursor.fetchmany(2000)
                if not rows:
                    break
                while rows:
                    if writer is None:
                        writer = _ChunkWriter(self.work_dir)
                    room = self.chunk_rows - writer.rows
                    writer.add(rows[:room])
                    rows = rows[room:]
                    if writer.rows >= self.chunk_rows:
                        self._store_chunk(conn, writer, source_id, game, map_, category, stars)
                        writer = None
            if writer is not None and writer.rows:
                self._store_chunk(conn, writer, source_id, game, map_, category, stars)

    def _store_chunk(self, conn: sqlite3.Connection, writer: _ChunkWriter, source_id: int,
                     game: int, map_: int, category: int, stars: Optional[int]) -> None:
        path = writer.finish()
        try:
            name = f"{CHUNK_DIR}{_sha(path)[:24]}.sqlite"
            size = path.stat().st_size
            if name not in self._existing:
                self.storage.put_file(name, path)
                self._existing.add(name)
                self._up_files += 1
                self._up_bytes += size
        finally:
            path.unlink(missing_ok=True)
        cur = conn.execute(
            "INSERT INTO chunks (source, name, game, map, category, stars, raids, bytes) VALUES (?,?,?,?,?,?,?,?)",
            (source_id, name, game, map_, category, stars, writer.rows, size),
        )
        chunk_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO combos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(chunk_id, game, map_, sp, te, sh, stars, category, n) for (sp, te, sh), n in writer.combos.items()],
        )
        conn.executemany(
            "INSERT INTO items VALUES (?, ?, ?, ?, ?)",
            [(chunk_id, te, item, count, n) for (te, item, count), n in writer.items.items()],
        )

    def _drop(self, conn: sqlite3.Connection, source_id: int) -> None:
        chunk_ids = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE source = ?", (source_id,))]
        for chunk_id in chunk_ids:
            conn.execute("DELETE FROM combos WHERE chunk = ?", (chunk_id,))
            conn.execute("DELETE FROM items WHERE chunk = ?", (chunk_id,))
        conn.execute("DELETE FROM chunks WHERE source = ?", (source_id,))
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))

    # -- the catalog --

    def _publish(self, conn: sqlite3.Connection, report: Callable[[str], None]) -> PackReport:
        tmp = self.work_dir / ".catalog.sqlite"
        tmp.unlink(missing_ok=True)
        cat = sqlite3.connect(str(tmp))
        try:
            cat.executescript(_CATALOG_SCHEMA)
            cat.execute("ATTACH DATABASE ? AS m", (str(self.manifest_path),))
            cat.executescript("""
                INSERT INTO names SELECT id, kind, text, key FROM m.names ORDER BY id;
                INSERT INTO files SELECT key, game, map, stars, category, raids, skipped, capped, error
                    FROM m.sources ORDER BY key;
                INSERT INTO chunks SELECT id, name, game, map, category, stars, raids, bytes FROM m.chunks ORDER BY id;
                INSERT INTO combos SELECT * FROM m.combos ORDER BY chunk, species, tera, shiny;
                INSERT INTO items SELECT * FROM m.items ORDER BY chunk, item, tera, count;
            """)
            cat.commit()
            cat.execute("DETACH DATABASE m")
            cat.executescript(_CATALOG_INDEXES)
            raids = cat.execute("SELECT COALESCE(SUM(raids), 0) FROM chunks").fetchone()[0]
            chunk_bytes = cat.execute("SELECT COALESCE(SUM(bytes), 0) FROM chunks").fetchone()[0]
            chunk_names = {r[0] for r in cat.execute("SELECT name FROM chunks")}
            for key, value in (("version", str(PACK_VERSION)), ("raids", str(raids))):
                cat.execute("INSERT INTO info VALUES (?, ?)", (key, value))
            cat.commit()
            cat.execute("VACUUM")
        finally:
            cat.close()
        try:
            catalog_name = f"catalog-{_sha(tmp)[:24]}.sqlite"
            catalog_bytes = tmp.stat().st_size
            existing = self.storage.keys()
            uploaded = uploaded_bytes = 0
            if catalog_name not in existing:
                self.storage.put_file(catalog_name, tmp)
                uploaded += 1
                uploaded_bytes += catalog_bytes
        finally:
            tmp.unlink(missing_ok=True)

        old = read_pointer(self.storage)
        changed = old.get("catalog") != catalog_name
        previous = old.get("catalog") if changed else old.get("previous")
        if changed:
            self.storage.put_bytes(POINTER, json.dumps({
                "version": PACK_VERSION,
                "catalog": catalog_name,
                "previous": previous,
                "raids": raids,
                "chunks": len(chunk_names),
                "bytes": chunk_bytes + catalog_bytes,
                "built": int(time.time()),
            }, indent=1).encode())
            report(f"Published {raids:,} raids in {len(chunk_names):,} chunks")

        # Keep what the new catalog and the one before it use (a running bot may still be on the old one).
        keep = {POINTER, catalog_name, *chunk_names}
        if previous and previous in existing:
            keep.add(previous)
            keep.update(_catalog_chunks(self.storage, previous, self.work_dir))
        deleted = 0
        for key in sorted(existing - keep):
            if key.startswith(CHUNK_DIR) or (key.startswith("catalog-") and key.endswith(".sqlite")):
                self.storage.delete(key)
                deleted += 1
        return PackReport(raids, len(chunk_names), chunk_bytes + catalog_bytes, self._up_files + uploaded,
                          self._up_bytes + uploaded_bytes, deleted, catalog_name, changed)


def _catalog_chunks(storage: Storage, catalog: str, tmp: Path) -> Set[str]:
    path = storage.local_path(catalog)
    temp = None
    if path is None:
        temp = path = tmp / ".previous-catalog.sqlite"
        try:
            storage.get_file(catalog, path)
        except Exception:
            log.warning("Couldn't read the previous catalog %s; its chunks may be removed", catalog)
            return set()
    try:
        conn = _connect(path)
        try:
            return {row[0] for row in conn.execute("SELECT name FROM chunks")}
        finally:
            conn.close()
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def read_pointer(storage: Storage) -> dict:
    raw = storage.get_bytes(POINTER)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("%s in %s isn't valid JSON", POINTER, storage.describe())
        return {}
    return data if isinstance(data, dict) else {}


# ---- reading a pack ------------------------------------------------------------


class ChunkCache:
    """Chunks downloaded from a bucket, kept on disk up to ``max_bytes`` (oldest used go first)."""

    def __init__(self, storage: Storage, folder: Path, max_bytes: int):
        self.storage = storage
        self.folder = Path(folder)
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._fetching: Dict[str, threading.Lock] = {}

    def path(self, key: str) -> Path:
        local = self.storage.local_path(key)
        if local is not None:
            return local
        dest = self.folder / key
        with self._lock:
            fetch_lock = self._fetching.setdefault(key, threading.Lock())
        with fetch_lock:
            if dest.is_file():
                os.utime(dest)  # mark as recently used
                return dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".{dest.name}.{threading.get_ident()}.part")
            started = time.monotonic()
            self.storage.get_file(key, tmp)
            os.replace(tmp, dest)
            log.info("Fetched %s (%d KB) in %.1fs", key, dest.stat().st_size // 1024, time.monotonic() - started)
        self.trim(keep=dest)
        return dest

    def trim(self, keep: Optional[Path] = None) -> None:
        with self._lock:
            files = [p for p in (self.folder / CHUNK_DIR).glob("*.sqlite") if p.is_file()]
            files.sort(key=lambda p: p.stat().st_mtime)
            total = sum(p.stat().st_size for p in files)
            for path in files:
                if total <= self.max_bytes:
                    break
                if keep is not None and path == keep:
                    continue
                size = path.stat().st_size
                path.unlink(missing_ok=True)  # open readers keep their copy until they close it
                total -= size

    def size(self) -> int:
        folder = self.folder / CHUNK_DIR
        return sum(p.stat().st_size for p in folder.glob("*.sqlite")) if folder.is_dir() else 0


@dataclass
class Combo:
    species: str
    tera: str
    shiny: bool
    stars: Optional[int]
    category: str
    raids: int


@dataclass
class _Segment:
    chunk: str
    where: str
    params: Tuple[object, ...]
    order: str
    count: Optional[int]  # None: count it in the chunk when asked


class ResultSet:
    """A search spread over one or more chunks. Rows are fetched only when shown."""

    def __init__(self, catalog: "Catalog", place: "Place", species: Optional[Sequence[int]] = None,
                 tera: Optional[str] = None, shiny: Optional[bool] = None, stars: Optional[int] = None,
                 category: Optional[str] = None, item: Optional[str] = None):
        self.catalog = catalog
        self.place = place
        self.species = None if species is None else tuple(species)
        self.tera = tera
        self.shiny = shiny
        self.stars = stars
        self.category = category
        self.item = item
        self._segments: Optional[List[_Segment]] = None

    def narrow(self, tera: Optional[str] = None, shiny: Optional[bool] = None,
               stars: Optional[int] = None) -> "ResultSet":
        return ResultSet(
            self.catalog, self.place, self.species,
            tera or self.tera,
            self.shiny if shiny is None else shiny,
            self.stars if stars is None else stars,
            self.category, self.item,
        )

    # -- planning: which chunks, and how many raids in each (from the catalog) --

    def _filters(self, prefix: str = "") -> Tuple[List[str], List[object]]:
        c = self.catalog
        clauses = [f"{prefix}game = ?", f"{prefix}map = ?"]
        params: List[object] = [GAMES.index(self.place.game), MAPS.index(self.place.map_name)]
        if self.category is not None:
            clauses.append(f"{prefix}category = ?")
            params.append(c.name_id("category", self.category))
        if self.stars is not None:
            clauses.append(f"{prefix}stars = ?")
            params.append(self.stars)
        return clauses, params

    def segments(self) -> List[_Segment]:
        if self._segments is None:
            self._segments = self._plan()
        return self._segments

    def _plan(self) -> List[_Segment]:
        c = self.catalog
        tera_id = c.name_id("tera", self.tera) if self.tera else None
        chunk_names = c.chunk_names
        if self.item is not None:
            item_id = c.name_id("item", self.item)
            clauses, params = self._filters("c.")
            clauses.append("i.item = ?")
            params.append(item_id)
            if tera_id is not None:
                clauses.append("i.tera = ?")
                params.append(tera_id)
            rows = c.all(
                "SELECT i.chunk, i.count, SUM(i.raids) FROM items i JOIN chunks c ON c.id = i.chunk "
                f"WHERE {' AND '.join(clauses)} GROUP BY i.chunk, i.count ORDER BY i.count DESC, i.chunk",
                params,
            )
            inner, inner_params = self._chunk_filters(tera_id)
            exact = self.species is None and self.shiny is None
            return [
                _Segment(chunk_names[chunk], " AND ".join([*inner, "item_count(rewards, ?) = ?"]),
                         (*inner_params, item_id, count), "id", int(n) if exact else None)
                for chunk, count, n in rows
            ]
        clauses, params = self._filters()
        if self.species is not None:
            ids = list(self.species) or [-1]
            clauses.append(f"species IN ({','.join('?' * len(ids))})")
            params += ids
        if tera_id is not None:
            clauses.append("tera = ?")
            params.append(tera_id)
        if self.shiny is not None:
            clauses.append("shiny = ?")
            params.append(int(self.shiny))
        rows = c.all(
            f"SELECT chunk, SUM(raids) FROM combos WHERE {' AND '.join(clauses)} GROUP BY chunk ORDER BY chunk",
            params,
        )
        inner, inner_params = self._chunk_filters(tera_id)
        return [
            _Segment(chunk_names[chunk], " AND ".join(inner), tuple(inner_params), "id", int(n))
            for chunk, n in rows
        ]

    def _chunk_filters(self, tera_id: Optional[int]) -> Tuple[List[str], List[object]]:
        """The same search as a WHERE clause inside one chunk (names share ids with the catalog)."""
        clauses, params = self._filters()
        if self.species is not None:
            ids = list(self.species) or [-1]
            clauses.append(f"species IN ({','.join('?' * len(ids))})")
            params += ids
        if tera_id is not None:
            clauses.append("tera = ?")
            params.append(tera_id)
        if self.shiny is not None:
            clauses.append("shiny = ?")
            params.append(int(self.shiny))
        return clauses, params

    def _segment_count(self, segment: _Segment) -> int:
        if segment.count is None:
            row = self.catalog.chunk_one(segment.chunk, f"SELECT COUNT(*) FROM raids WHERE {segment.where}",
                                         segment.params)
            segment.count = int(row[0]) if row else 0
        return segment.count

    @property
    def count(self) -> int:
        return sum(self._segment_count(s) for s in self.segments())

    def __len__(self) -> int:
        return self.count

    def get(self, position: int) -> RaidSeed:
        if position < 0:
            raise IndexError(position)
        for segment in self.segments():
            n = self._segment_count(segment)
            if position < n:
                row = self.catalog.chunk_one(
                    segment.chunk,
                    f"SELECT {_RAID_COLUMNS} FROM raids WHERE {segment.where} ORDER BY {segment.order} "
                    "LIMIT 1 OFFSET ?",
                    (*segment.params, position),
                )
                if row is None:
                    break
                return self.catalog.raid(row)
            position -= n
        raise IndexError(position)

    def random(self, avoid: Optional[RaidSeed] = None) -> Optional[RaidSeed]:
        """A random raid: one chunk is opened and one row read."""
        total = self.count
        if not total:
            return None
        pick = self.get(random.randrange(total))
        if avoid is not None and pick == avoid and total > 1:
            pick = self.get(random.randrange(total))
        return pick

    def __iter__(self) -> Iterator[RaidSeed]:
        for segment in self.segments():
            conn = _connect(self.catalog.chunk_path(segment.chunk))
            try:
                for row in conn.execute(
                    f"SELECT {_RAID_COLUMNS} FROM raids WHERE {segment.where} ORDER BY {segment.order}",
                    segment.params,
                ):
                    yield self.catalog.raid(row)
            finally:
                conn.close()


class Place:
    """Searches within one game and map."""

    def __init__(self, catalog: "Catalog", game: str, map_name: str):
        self.catalog = catalog
        self.game = game
        self.map_name = map_name
        self.params = (GAMES.index(game), MAPS.index(map_name))

    def combos(self, species: Optional[Sequence[str]] = None, category: Optional[str] = None) -> List[Combo]:
        """Counts per Pokémon / Tera / shiny / stars / reward list, straight from the catalog."""
        c = self.catalog
        sql = "SELECT species, tera, shiny, stars, category, SUM(raids) FROM combos WHERE game = ? AND map = ?"
        params: List[object] = list(self.params)
        if species is not None:
            ids = [c.name_id("species", s) for s in species] or [-1]
            sql += f" AND species IN ({','.join('?' * len(ids))})"
            params += ids
        if category is not None:
            sql += " AND category = ?"
            params.append(c.name_id("category", category))
        sql += " GROUP BY species, tera, shiny, stars, category"
        names = c.names
        return [
            Combo(names.get(s, "?"), names.get(t, ""), bool(sh), st, names.get(cat, ""), int(n))
            for s, t, sh, st, cat, n in c.all(sql, params)
        ]

    @property
    def count(self) -> int:
        return self.catalog.scalar("SELECT SUM(raids) FROM combos WHERE game = ? AND map = ?", self.params)

    def species(self) -> List[str]:
        rows = self.catalog.all("SELECT DISTINCT species FROM combos WHERE game = ? AND map = ?", self.params)
        return sorted(self.catalog.names.get(r[0], "?") for r in rows)

    def everything(self) -> ResultSet:
        return ResultSet(self.catalog, self)

    def shinies(self) -> ResultSet:
        return ResultSet(self.catalog, self, shiny=True)

    def match_species(self, query: str) -> List[str]:
        """Exact name first; otherwise every Pokémon here whose name contains the query."""
        key = normalize(query)
        if not key:
            return []
        here = self.species()
        exact = [s for s in here if normalize(s) == key]
        return exact or [s for s in here if key in normalize(s)]

    def by_species(self, names: Sequence[str]) -> ResultSet:
        return ResultSet(self.catalog, self, species=[self.catalog.name_id("species", n) for n in names])

    def categories(self) -> List[Tuple[str, int]]:
        rows = self.catalog.all(
            "SELECT category, SUM(raids) FROM combos WHERE game = ? AND map = ? GROUP BY category", self.params
        )
        totals = [(self.catalog.names.get(cat, ""), int(n)) for cat, n in rows]
        return sorted(totals, key=lambda kv: (kv[0] == "", kv[0]))

    def reward_items(self, category: str) -> List[Tuple[str, int]]:
        """Every item raids in this list drop, with how many raids drop it (list's own items first)."""
        rows = self.catalog.all(
            "SELECT i.item, SUM(i.raids) FROM items i JOIN chunks c ON c.id = i.chunk "
            "WHERE c.game = ? AND c.map = ? AND c.category = ? GROUP BY i.item",
            (*self.params, self.catalog.name_id("category", category)),
        )
        names = self.catalog.names
        return sort_rewards([(names.get(i, "?"), int(n)) for i, n in rows], category)

    def by_category(self, category: str, item: Optional[str] = None) -> ResultSet:
        """Raids from one reward list; with an item, those that drop it, most of it first."""
        return ResultSet(self.catalog, self, category=category, item=item or None)


class Catalog:
    """The live catalog: counts and names on disk, chunks fetched on demand."""

    def __init__(self, path: Path, name: str, cache: ChunkCache):
        self.path = Path(path)
        self.name = name
        self.cache = cache
        conn = _connect(self.path)
        try:
            rows = conn.execute("SELECT id, kind, text FROM names").fetchall()
            self.chunk_names: Dict[int, str] = dict(conn.execute("SELECT id, name FROM chunks").fetchall())
            self.info = dict(conn.execute("SELECT key, value FROM info").fetchall())
        finally:
            conn.close()
        self.names: Dict[int, str] = {id_: text for id_, _kind, text in rows}
        self._ids: Dict[Tuple[str, str], int] = {(kind, text): id_ for id_, kind, text in rows}

    # catalog queries
    def all(self, sql: str, params: Sequence[object] = ()) -> list:
        conn = _connect(self.path)
        try:
            return conn.execute(sql, tuple(params)).fetchall()
        finally:
            conn.close()

    def scalar(self, sql: str, params: Sequence[object] = ()) -> int:
        rows = self.all(sql, params)
        return int(rows[0][0]) if rows and rows[0][0] is not None else 0

    def name_id(self, kind: str, text: str) -> int:
        return self._ids.get((kind, text), -1)

    # chunks
    def chunk_path(self, name: str) -> Path:
        return self.cache.path(name)

    def chunk_one(self, name: str, sql: str, params: Sequence[object] = ()):
        conn = _connect(self.chunk_path(name))
        try:
            return conn.execute(sql, tuple(params)).fetchone()
        finally:
            conn.close()

    def place(self, game: str, map_name: str) -> Place:
        return Place(self, game, map_name)

    def raid(self, row: tuple) -> RaidSeed:
        (_id, _file, game, map_, stars, progress, category, species, tera, shiny, seed, ivs,
         nature, ability, gender, height, weight, scale, drops, rewards) = row
        names = self.names
        info = {}
        for key, value in (("Ability", ability), ("Nature", nature), ("Gender", gender)):
            if value is not None:
                info[key] = names.get(value, "")
        body = {}
        for key, value in (("Height", height), ("Weight", weight), ("Scale", scale)):
            if value is not None:
                body[key] = str(value)
        items = [(names.get(i, "?"), n) for i, n in _item_counts(rewards)]
        category_name = names.get(category, "")
        return RaidSeed(
            pokemon=names.get(species, "?"),
            seed=f"{seed:08X}" if isinstance(seed, int) else str(seed),
            tera=names.get(tera, ""),
            shiny=bool(shiny),
            stars=stars,
            story_progress=progress,
            rewards=tuple(sort_rewards(items, category_name)),
            category=category_name,
            game=GAMES[game],
            map_name=MAPS[map_],
            drops=drops,
            stats=unpack_ivs(ivs),
            info=info,
            body=body,
        )

    def summary(self) -> Dict[str, Dict[str, int]]:
        result = {game: {m: 0 for m in MAPS} for game in GAMES}
        for game, map_, raids in self.all("SELECT game, map, SUM(raids) FROM combos GROUP BY game, map"):
            result[GAMES[game]][MAPS[map_]] = int(raids or 0)
        return result

    def files(self) -> list:
        return self.all("SELECT key, game, map, stars, category, raids, skipped, capped, error FROM files ORDER BY key")


def sort_rewards(items: List[Tuple[str, int]], category: str) -> List[Tuple[str, int]]:
    """Put the drops the list is about first (mints in a mints list), then the biggest counts."""
    stems = [w.rstrip("s") for w in category.lower().split() if len(w) > 3]

    def key(item: Tuple[str, int]):
        name, count = item
        about = any(stem and stem in name.lower() for stem in stems)
        return (not about, -count, name)

    return sorted(items, key=key)


class PackReader:
    """Follows ``current.json`` and opens the catalog it names."""

    def __init__(self, storage: Storage, cache_dir: Path, cache_bytes: int):
        self.storage = storage
        self.cache = ChunkCache(storage, cache_dir, cache_bytes)
        self.cache_dir = Path(cache_dir)
        self.catalog: Optional[Catalog] = None
        self._lock = threading.Lock()

    def refresh(self) -> bool:
        """Switch to a new catalog if one was published. Returns True if it changed."""
        with self._lock:
            pointer = read_pointer(self.storage)
            name = pointer.get("catalog")
            if not name:
                changed = self.catalog is not None
                self.catalog = None
                return changed
            if self.catalog is not None and self.catalog.name == name:
                return False
            if int(pointer.get("version", 0)) > PACK_VERSION:
                log.error("The seed pack was made by a newer bot version; update the bot to read it")
                return False
            path = self.storage.local_path(name)
            if path is None:
                folder = self.cache_dir / "catalog"
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / name
                if not path.is_file():
                    tmp = path.with_name(f".{name}.part")
                    self.storage.get_file(name, tmp)
                    os.replace(tmp, path)
                for old in folder.glob("catalog-*.sqlite"):
                    if old != path:
                        old.unlink(missing_ok=True)
            self.catalog = Catalog(path, name, self.cache)
            log.info("Seed pack: %s raids in %s chunks from %s", pointer.get("raids"), pointer.get("chunks"),
                     self.storage.describe())
            return True


# ---- what the bot uses ---------------------------------------------------------


class PackStore:
    """The bot's view of the seeds.

    With a bucket: reads the pack that ``tools/import_seeds.py`` uploaded.
    Without one: packs the seed files in the data folder into ``data/.pack`` itself
    and reads that, so both ways search exactly the same way.
    """

    def __init__(self, data_dir: Path, legacy_dir: Optional[Path] = None, bucket: Optional[Storage] = None,
                 work_dir: Optional[Path] = None, cache_bytes: int = 256 << 20, max_per_combo: int = 0,
                 chunk_rows: int = CHUNK_ROWS):
        self.data_dir = Path(data_dir)
        self.legacy_dir = Path(legacy_dir) if legacy_dir else None
        self.work_dir = Path(work_dir) if work_dir else self.data_dir  # where .pack, .work and .cache go
        self.bucket = bucket
        self.builder: Optional[PackBuilder] = None
        if bucket is None:
            storage: Storage = LocalStorage(self.work_dir / ".pack")
            self.builder = PackBuilder(self.work_dir / ".work", storage, chunk_rows, max_per_combo)
        else:
            storage = bucket
        self.storage = storage
        self.reader = PackReader(storage, self.work_dir / ".cache", cache_bytes)
        self.building = False
        self.progress = ""
        self._lock = threading.Lock()

    def inputs(self) -> List[Input]:
        found: List[Input] = [LocalInput(self.data_dir)]
        if self.legacy_dir and self.legacy_dir.resolve() != self.data_dir.resolve():
            # Old layout: Scarlet/paldea.json next to bot.py.
            for game in GAMES:
                for folder in (game, game.lower()):
                    if (self.legacy_dir / folder).is_dir():
                        found.append(LocalInput(self.legacy_dir / folder, prefix=f"{folder}/"))
        return found

    def current(self) -> Optional[Catalog]:
        return self.reader.catalog

    def refresh(self, progress: Progress = None) -> bool:
        """Pick up new seeds. Slow the first time with a big local folder, so run it in a thread."""
        with self._lock:
            self.building = True
            try:
                def report(text: str) -> None:
                    self.progress = text
                    if progress:
                        progress(text)

                if self.builder is not None:
                    self.builder.update(self.inputs(), report)
                return self.reader.refresh()
            finally:
                self.building = False
                self.progress = ""

    def files(self) -> list:
        catalog = self.reader.catalog
        return [FileReport(*row) for row in catalog.files()] if catalog else []

    def summary(self) -> Dict[str, Dict[str, int]]:
        catalog = self.reader.catalog
        if catalog is None:
            return {game: {m: 0 for m in MAPS} for game in GAMES}
        return catalog.summary()

    def size_on_disk(self) -> int:
        """Bytes this bot keeps on its own disk for searching."""
        folders = [self.work_dir / ".pack", self.work_dir / ".work"] if self.builder else [self.reader.cache_dir]
        return sum(p.stat().st_size for f in folders if f.is_dir() for p in f.rglob("*") if p.is_file())

    def describe(self) -> str:
        return self.storage.describe()
