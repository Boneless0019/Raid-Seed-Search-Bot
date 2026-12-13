"""Settings, read from environment variables (or a .env file next to bot.py)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SPRITE_URL = "https://img.pokemondb.net/sprites/home/{style}/{slug}.png"


def _flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _path(name: str, default: Path) -> Path:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    path = Path(value).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


def _int(name: str) -> Optional[int]:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise SystemExit(f"{name} must be a number (a Discord server ID), got {value!r}.")


def _count(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {value!r}.")


@dataclass
class Settings:
    token: str = ""
    prefix: str = "!"
    enable_prefix_commands: bool = True
    raid_bot_prefix: str = "$"
    data_dir: Path = BASE_DIR / "data"
    images_dir: Path = BASE_DIR / "images"
    sprite_url_template: str = DEFAULT_SPRITE_URL
    github_url: str = "https://github.com/Boneless0019/Raid-Seed-Search-Bot"
    dev_guild_id: Optional[int] = None
    sync_commands: bool = True
    max_seeds_per_combo: int = 0
    cache_mb: int = 256
    legacy_data_dir: Path = field(default=BASE_DIR)

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            from dotenv import load_dotenv
        except ImportError:  # python-dotenv is optional at runtime
            pass
        else:
            load_dotenv(BASE_DIR / ".env")

        return cls(
            token=os.getenv("DISCORD_TOKEN", "").strip(),
            prefix=os.getenv("COMMAND_PREFIX", "!").strip() or "!",
            enable_prefix_commands=_flag("ENABLE_PREFIX_COMMANDS", True),
            raid_bot_prefix=os.getenv("RAID_BOT_PREFIX", "$").strip(),
            data_dir=_path("DATA_DIR", BASE_DIR / "data"),
            images_dir=_path("IMAGES_DIR", BASE_DIR / "images"),
            sprite_url_template=os.getenv("SPRITE_URL_TEMPLATE", DEFAULT_SPRITE_URL).strip(),
            github_url=os.getenv(
                "GITHUB_URL", "https://github.com/Boneless0019/Raid-Seed-Search-Bot"
            ).strip(),
            dev_guild_id=_int("DEV_GUILD_ID"),
            sync_commands=_flag("SYNC_COMMANDS", True),
            max_seeds_per_combo=_count("MAX_SEEDS_PER_COMBO"),
            cache_mb=_count("SEED_CACHE_MB") or 256,
        )
