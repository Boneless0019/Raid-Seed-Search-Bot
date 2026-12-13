"""Where seed files come from: a folder, a .zip, a .json, or a download link.

Every input yields its seed files one at a time as ``Member`` objects, each with a
key (what the pack calls it), a fingerprint (to tell whether it changed since the
last import) and a way to open it as text. Nothing is unpacked to disk.

A .zip that's being downloaded is read *as it arrives* (``iter_zip_stream``): the
1.7 GB shiny seeds zip never has to be saved, which matters on hosts with 1 GB of
disk.
"""

from __future__ import annotations

import html
import io
import logging
import re
import struct
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, List, Optional

log = logging.getLogger(__name__)

_NOT_SEED_FILES = {"tera_emojis.json", "tera_emojis.example.json", "package.json"}
_BLOCK = 1 << 20


@dataclass
class Member:
    key: str
    fingerprint: Optional[str]  # None: unknown until read (always re-read)
    opener: Callable[[], io.TextIOBase]
    skip: Callable[[], None] = lambda: None  # for streamed zips: move past it without reading it

    def open(self) -> io.TextIOBase:
        return self.opener()


def _is_seed_name(name: str) -> bool:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    return (
        base.lower().endswith(".json")
        and base.lower() not in _NOT_SEED_FILES
        and not name.startswith("__MACOSX/")
        and not any(part.startswith(".") for part in name.split("/"))
    )


class Input:
    """A place seed files come from."""

    name: str  # key prefix for its members
    fingerprint: Optional[str] = None  # set for downloads: unchanged means every member is unchanged

    def members(self) -> Iterator[Member]:
        raise NotImplementedError

    def describe(self) -> str:
        return self.name


# ---- files on disk -------------------------------------------------------------


def _open_text(path: Path) -> io.TextIOBase:
    return path.open("r", encoding="utf-8-sig")


def _zip_members(path: Path, prefix: str) -> Iterator[Member]:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = [i for i in archive.infolist() if not i.is_dir() and _is_seed_name(i.filename)]
    except (zipfile.BadZipFile, OSError) as exc:
        log.warning("Skipping %s: not a readable zip file (%s)", path, exc)
        return
    for info in infos:
        def opener(member: str = info.filename) -> io.TextIOBase:
            archive = zipfile.ZipFile(path)
            text = io.TextIOWrapper(archive.open(member), encoding="utf-8-sig")
            text._seed_archive = archive  # type: ignore[attr-defined]  # keep the zip open while reading
            return text

        yield Member(f"{prefix}::{info.filename}", f"crc:{info.CRC:08x}:{info.file_size}", opener)


class LocalInput(Input):
    """A folder (searched all the way down), or one .zip or .json file."""

    def __init__(self, path: Path, prefix: str = "", skip: Optional[List[Path]] = None):
        self.path = Path(path)
        self.prefix = prefix
        self.name = prefix + (self.path.name if self.path.is_file() else "")
        self.skip = [p.resolve() for p in (skip or [])]

    def members(self) -> Iterator[Member]:
        if self.path.is_file():
            base, paths = self.path.parent, [self.path]
        elif self.path.is_dir():
            base, paths = self.path, sorted(self.path.rglob("*"))
        else:
            return
        for path in paths:
            rel = path.relative_to(base)
            if not path.is_file() or any(part.startswith(".") for part in rel.parts):
                continue
            if any(s == path.resolve() or s in path.resolve().parents for s in self.skip):
                continue
            key = self.prefix + rel.as_posix()
            suffix = path.suffix.lower()
            if suffix == ".zip":
                yield from _zip_members(path, key)
            elif suffix == ".json" and _is_seed_name(path.name):
                stat = path.stat()
                yield Member(key, f"file:{stat.st_size}:{stat.st_mtime_ns}", lambda p=path: _open_text(p))

    def describe(self) -> str:
        return str(self.path)


# ---- reading a zip as it downloads ----------------------------------------------


class _Pushback:
    """A byte stream we can put bytes back into (the zip reader overshoots at the end of each file)."""

    def __init__(self, raw: BinaryIO):
        self.raw = raw
        self.buffer = b""
        self.total = 0

    def read(self, size: int) -> bytes:
        if self.buffer:
            out, self.buffer = self.buffer[:size], self.buffer[size:]
            if len(out) == size:
                return out
            more = self.raw.read(size - len(out))
            self.total += len(more)
            return out + more
        data = self.raw.read(size)
        self.total += len(data)
        return data

    def read_exact(self, size: int) -> bytes:
        parts, need = [], size
        while need:
            data = self.read(need)
            if not data:
                raise EOFError("the zip file ends too early (download cut off?)")
            parts.append(data)
            need -= len(data)
        return b"".join(parts)

    def unread(self, data: bytes) -> None:
        self.buffer = data + self.buffer


_LOCAL = struct.Struct("<4sHHHHHIIIHH")
_STORED, _DEFLATED = 0, 8


class _StreamedMember(io.RawIOBase):
    """One file's bytes inside a zip that's being read front to back."""

    def __init__(self, source: _Pushback, method: int, flags: int, crc: int, csize: Optional[int],
                 size: Optional[int], zip64: bool):
        self.source = source
        self.method = method
        self.flags = flags
        self.want_crc = crc
        self.left = csize  # compressed bytes left (None: unknown, deflate finds its own end)
        self.size = size
        self.zip64 = zip64
        self.done = False
        self.crc = 0
        self.got = 0
        self.inflate = zlib.decompressobj(-15) if method == _DEFLATED else None
        self.pending = b""
        if method not in (_STORED, _DEFLATED):
            raise ValueError(f"zip compression method {method} isn't supported (use normal zip compression)")
        if method == _STORED and csize is None:
            raise ValueError("can't stream an uncompressed zip entry of unknown size")

    def readable(self) -> bool:
        return True

    def _next_input(self) -> bytes:
        want = _BLOCK if self.left is None else min(_BLOCK, self.left)
        if want == 0:
            return b""
        data = self.source.read(want)
        if not data:
            raise EOFError("the zip file ends too early (download cut off?)")
        if self.left is not None:
            self.left -= len(data)
        return data

    def _produce(self) -> bytes:
        if self.done:
            return b""
        if self.method == _STORED:
            data = self._next_input()
            if not data:
                self._finish()
            return data
        while True:
            if self.inflate.eof:  # type: ignore[union-attr]
                self.source.unread(self.inflate.unused_data)  # type: ignore[union-attr]
                self._finish()
                return b""
            raw = self._next_input()
            if not raw:
                self._finish()
                return b""
            out = self.inflate.decompress(raw)  # type: ignore[union-attr]
            if out:
                return out

    def _finish(self) -> None:
        if self.done:
            return
        self.done = True
        if self.flags & 0x08:  # sizes and CRC come after the data
            head = self.source.read_exact(4)
            if head == b"PK\x07\x08":  # the descriptor's signature is optional
                head = self.source.read_exact(4)
            crc = struct.unpack("<I", head)[0]
            self.source.read_exact(16 if self.zip64 else 8)
            self.want_crc = crc
        if (self.crc & 0xFFFFFFFF) != self.want_crc:
            raise ValueError("zip file is damaged (checksum doesn't match; download cut off?)")

    def readinto(self, buffer) -> int:
        while not self.pending:
            if self.done:
                return 0
            self.pending = self._produce()
            if self.pending:
                self.crc = zlib.crc32(self.pending, self.crc)
                self.got += len(self.pending)
        n = min(len(buffer), len(self.pending))
        buffer[:n] = self.pending[:n]
        self.pending = self.pending[n:]
        return n

    def drain(self) -> None:
        """Read to the end, so the next file's header is next."""
        while not self.done:
            data = self._produce()
            if data:
                self.crc = zlib.crc32(data, self.crc)

    def skip_raw(self) -> None:
        """Jump over the compressed bytes without unpacking them (only when the header gave the size)."""
        while self.left:
            n = min(_BLOCK, self.left)
            self.source.read_exact(n)
            self.left -= n
        self.done = True


def iter_zip_stream(raw: BinaryIO, prefix: str) -> Iterator[Member]:
    """Members of a zip read front to back. Each must be opened (or skipped) before the next one."""
    source = _Pushback(raw)
    while True:
        signature = source.read(4)
        if len(signature) < 4 or signature in (b"PK\x01\x02", b"PK\x05\x06", b"PK\x06\x06"):
            return  # the central directory: no more files
        if signature != b"PK\x03\x04":
            raise ValueError("this isn't a zip file, or it's damaged")
        (_sig, _ver, flags, method, _t, _d, crc, csize, size, name_len, extra_len) = _LOCAL.unpack(
            signature + source.read_exact(_LOCAL.size - 4)
        )
        name = source.read_exact(name_len).decode("utf-8" if flags & 0x800 else "cp437")
        extra = source.read_exact(extra_len)
        zip64 = False
        pos = 0
        while pos + 4 <= len(extra):
            tag, length = struct.unpack_from("<HH", extra, pos)
            if tag == 0x0001:
                zip64 = True
                values = extra[pos + 4:pos + 4 + length]
                fields = [struct.unpack_from("<Q", values, i)[0] for i in range(0, len(values) - 7, 8)]
                if size == 0xFFFFFFFF and fields:
                    size = fields.pop(0)
                if csize == 0xFFFFFFFF and fields:
                    csize = fields.pop(0)
            pos += 4 + length
        known = not flags & 0x08
        member = _StreamedMember(
            source, method, flags, crc, csize if known else None, size if known else None, zip64,
        )
        if flags & 0x01:
            raise ValueError(f"{name} is password-protected")
        if name.endswith("/") or not _is_seed_name(name):
            if known:
                member.skip_raw()
            else:
                member.drain()
            continue
        opened = []

        def opener(m: _StreamedMember = member) -> io.TextIOBase:
            opened.append(m)
            return io.TextIOWrapper(io.BufferedReader(m, buffer_size=_BLOCK), encoding="utf-8-sig")

        def skip(m: _StreamedMember = member, can_jump: bool = known) -> None:
            if can_jump:
                m.skip_raw()
            else:
                m.drain()

        yield Member(f"{prefix}::{name}", f"crc:{crc:08x}:{size}" if known else None, opener, skip)
        if not member.done:
            member.drain()  # the caller stopped early (e.g. a broken file): move to the next one


# ---- downloads -----------------------------------------------------------------

_DRIVE_ID = re.compile(r"(?:/file/d/|[?&]id=)([A-Za-z0-9_-]{20,})")
_BARE_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{25,}")


def drive_file_id(text: str) -> Optional[str]:
    """The file id in a Google Drive file link, or a bare id."""
    if _BARE_DRIVE_ID.fullmatch(text):
        return text
    if "drive.google.com" not in text and "drive.usercontent.google.com" not in text:
        return None
    found = _DRIVE_ID.search(text)
    return found.group(1) if found else None


def _request(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "seed-importer"}), timeout=120)


def open_download(url: str):
    """Open a link for reading, getting past Google Drive's "can't scan this file for viruses" page."""
    file_id = drive_file_id(url)
    if file_id:
        if "/folders/" in url:
            raise ValueError("that's a Drive folder link; share each .zip file and use its own link")
        url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    response = _request(url)
    if "text/html" in response.headers.get("Content-Type", ""):
        page = response.read(2 << 20).decode("utf-8", "replace")
        response.close()
        action = re.search(r'<form[^>]+action="([^"]+)"', page)
        fields = dict(re.findall(r'<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', page))
        if not action or not fields:
            raise ValueError("got a web page instead of the file; is it shared as 'Anyone with the link'?")
        response = _request(html.unescape(action.group(1)) + "?" + urllib.parse.urlencode(fields))
    return response


def _download_name(response, fallback: str) -> str:
    disposition = response.headers.get("Content-Disposition", "")
    match = re.search(r"filename\*=UTF-8''([^;]+)", disposition) or re.search(r'filename="([^"]+)"', disposition)
    return Path(urllib.parse.unquote(match.group(1))).name if match else fallback


class UrlInput(Input):
    """A .zip or .json at a link (Google Drive file links and bare Drive file ids work), read as it downloads."""

    def __init__(self, url: str, opener: Callable[[str], object] = open_download):
        self.url = url
        self.opener = opener
        self.response = None
        file_id = drive_file_id(url)
        self.name = f"drive-{file_id}" if file_id else re.sub(r"[^A-Za-z0-9._-]+", "_", url)[-80:]
        self.fingerprint: Optional[str] = None
        self.size = 0

    def connect(self) -> None:
        """Start the download and read its headers (name, size, version) without reading the body."""
        if self.response is None:
            self.response = self.opener(self.url)
            headers = self.response.headers
            self.size = int(headers.get("Content-Length") or 0)
            self.name = _download_name(self.response, self.name)
            tag = headers.get("ETag") or ""
            modified = headers.get("Last-Modified") or ""
            self.fingerprint = f"url:{tag}:{modified}:{self.size}" if (tag or modified) and self.size else None

    def close(self) -> None:
        if self.response is not None:
            self.response.close()
            self.response = None

    def members(self) -> Iterator[Member]:
        self.connect()
        response = self.response
        try:
            head = response.read(4)
            body = _Prefixed(head, response)
            if head.startswith(b"PK"):
                yield from iter_zip_stream(body, self.name)
            else:
                yield Member(self.name, None,
                             lambda: io.TextIOWrapper(io.BufferedReader(body, buffer_size=_BLOCK), encoding="utf-8-sig"))
        finally:
            self.close()

    def describe(self) -> str:
        return self.url


class _Prefixed(io.RawIOBase):
    def __init__(self, head: bytes, rest):
        self.head = head
        self.rest = rest

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self.head:
            n = min(len(buffer), len(self.head))
            buffer[:n] = self.head[:n]
            self.head = self.head[n:]
            return n
        data = self.rest.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self.head + self.rest.read()
        if self.head:
            out, self.head = self.head[:size], self.head[size:]
            return out
        return self.rest.read(size)


def input_for(text: str) -> Input:
    """A path, a link, or a bare Google Drive file id."""
    if text.startswith(("http://", "https://")):
        return UrlInput(text)
    path = Path(text).expanduser()
    if path.exists():
        return LocalInput(path.resolve())
    if drive_file_id(text):
        return UrlInput(text)
    raise FileNotFoundError(text)
