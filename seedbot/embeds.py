"""All the embeds the bot shows, in one place so they look consistent."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

import discord

from .data import RaidSeed

log = logging.getLogger(__name__)

BRAND = discord.Color.from_rgb(255, 107, 53)  # Rotom orange
OK = discord.Color.green()
WARN = discord.Color.orange()
ERROR = discord.Color.red()

TERA_COLORS: Dict[str, int] = {
    "Normal": 0xA8A878, "Fire": 0xF08030, "Water": 0x6890F0, "Electric": 0xF8D030,
    "Grass": 0x78C850, "Ice": 0x98D8D8, "Fighting": 0xC03028, "Poison": 0xA040A0,
    "Ground": 0xE0C068, "Flying": 0xA890F0, "Psychic": 0xF85888, "Bug": 0xA8B820,
    "Rock": 0xB8A038, "Ghost": 0x705898, "Dragon": 0x7038F8, "Dark": 0x705848,
    "Steel": 0xB8B8D0, "Fairy": 0xEE99AC, "Stellar": 0x40B5A5,
}

FIELD_LIMIT = 1024


def load_tera_emojis(path: Path) -> Dict[str, str]:
    """Optional tera_emojis.json: {"Fire": "<:fire:1234567890>", ...}."""
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        return {str(k).title(): str(v) for k, v in raw.items() if v}
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("Could not read %s: %s", path, exc)
        return {}


def clip(text: str, limit: int = FIELD_LIMIT) -> str:
    text = text or "—"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def sprite_slug(name: str) -> str:
    """'Iron Valiant' -> 'iron-valiant', 'Nidoran♀' -> 'nidoran-f', 'Tauros (Paldea)' -> 'tauros'."""
    name = re.sub(r"\s*\(.*?\)", "", name).lower().replace("♀", "-f").replace("♂", "-m").replace("é", "e")
    name = re.sub(r"[.'’:()]", "", name)
    name = re.sub(r"[^a-z0-9]+", "-", name)
    return name.strip("-")


def image_file_name(name: str) -> str:
    """File naming used by the original bot's images/ folder."""
    return (
        name.lower().replace(" ", "_").replace("(", "").replace(")", "")
        .replace(".", "").replace("♀", "f").replace("♂", "m")
    ) + ".png"


class Images:
    def __init__(self, images_dir: Path, url_template: str = ""):
        self.images_dir = images_dir
        self.url_template = url_template

    def local_path(self, seed: RaidSeed) -> Optional[Path]:
        folder = self.images_dir / ("shiny" if seed.shiny else "regular")
        path = folder / image_file_name(seed.pokemon)
        return path if path.is_file() else None

    def thumbnail(self, seed: RaidSeed) -> Tuple[Optional[str], Optional[discord.File]]:
        """(url for embed thumbnail, file to attach or None)."""
        path = self.local_path(seed)
        if path:
            # Discord attachment names can't contain odd characters.
            safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", path.name)
            return f"attachment://{safe}", discord.File(path, filename=safe)
        if self.url_template:
            url = self.url_template.format(
                slug=sprite_slug(seed.pokemon), style="shiny" if seed.shiny else "normal"
            )
            return url, None
        return None, None


def tera_label(tera: str, emojis: Dict[str, str]) -> str:
    emoji = emojis.get(tera)
    return f"{emoji} {tera}" if emoji else tera


def seed_embed(
    seed: RaidSeed,
    *,
    game: str,
    map_name: str,
    emojis: Dict[str, str],
    thumbnail_url: Optional[str] = None,
    page: Optional[Tuple[int, int]] = None,
    command: Optional[str] = None,
) -> discord.Embed:
    shiny = "✨ " if seed.shiny else ""
    embed = discord.Embed(
        title=f"{shiny}{seed.pokemon}",
        description=f"**{game or seed.game}** · {map_name or seed.map_name}"
        + (f" · {seed.difficulty}" if seed.difficulty else "")
        + (f" · {seed.category.title()}" if seed.category else ""),
        color=TERA_COLORS.get(seed.tera, BRAND.value),
    )
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)

    embed.add_field(name="Seed", value=f"`{seed.seed}`", inline=True)
    embed.add_field(name="Tera Type", value=tera_label(seed.tera, emojis) or "—", inline=True)
    embed.add_field(name="Shiny", value="Yes ✨" if seed.shiny else "No", inline=True)

    if seed.stats:
        stats = " · ".join(f"{k} `{v}`" for k, v in seed.stats.items())
        embed.add_field(name="Stats", value=clip(stats), inline=False)
    info = {k: v for k, v in seed.info.items() if k != "Tera" and v}
    if info:
        embed.add_field(
            name="Details", value=clip("\n".join(f"{k}: **{v}**" for k, v in info.items())), inline=True
        )
    if seed.body:
        embed.add_field(
            name="Size", value=clip("\n".join(f"{k}: **{v}**" for k, v in seed.body.items())), inline=True
        )
    if seed.rewards:
        rewards = " · ".join(f"{name} ×{count}" for name, count in seed.rewards)
        embed.add_field(name="Rewards", value=clip(rewards), inline=False)
    if command:
        embed.add_field(name="Raid request command", value=f"```{command}```", inline=False)

    footer = []
    if page:
        footer.append(f"Result {page[0]} of {page[1]}")
    footer.append("Rotom's Seed Search")
    embed.set_footer(text=" · ".join(footer))
    return embed


def simple(title: str, description: str, color: discord.Color = BRAND) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color)


def error(title: str, description: str) -> discord.Embed:
    return discord.Embed(title=f"⚠️ {title}", description=description, color=ERROR)


def command_list(commands: Sequence[Tuple[str, str]], *, slash: bool, prefix: Optional[str]) -> str:
    lines = []
    for name, text in commands:
        ways = []
        if slash:
            ways.append(f"`/{name}`")
        if prefix:
            ways.append(f"`{prefix}{name}`")
        lines.append(f"{' or '.join(ways)}\n{text}")
    return "\n\n".join(lines)
