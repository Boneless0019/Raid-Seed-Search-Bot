"""The step-by-step menus (dropdowns, buttons and pop-up forms).

Every search happens in one private message that updates in place:
pick game and map -> pick what you're after -> narrow it down -> browse results.
Results are read from the search index one page at a time, never as a whole list.
From a slash command the message is only visible to you; from a ``!`` command
it's sent to your DMs.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import discord

from . import embeds
from .data import GAMES, MAPS, RaidSeed
from .pack import Combo, Place, ResultSet
from .raid import raid_command

if TYPE_CHECKING:
    from .bot import SeedBot

log = logging.getLogger(__name__)

MENU_TIMEOUT = 300  # seconds of no clicks before a menu switches off

MODES = {
    "search": ("🔎", "Search by Pokémon"),
    "rewards": ("🎁", "Browse by Reward"),
    "randomshiny": ("✨", "Random Shiny"),
}
GAME_EMOJI = {"Scarlet": "🔴", "Violet": "🟣"}
MAP_EMOJI = {"Paldea": "🗺️", "Kitakami": "🏞️", "Blueberry": "🏫"}


@dataclass
class Session:
    bot: "SeedBot"
    owner_id: int
    mode: str
    game: Optional[str] = None
    map_name: Optional[str] = None
    place: Optional[Place] = None
    message: Optional[discord.Message] = None
    last_interaction: Optional[discord.Interaction] = None
    view: Optional[discord.ui.View] = None

    @property
    def title(self) -> str:
        emoji, name = MODES[self.mode]
        return f"{emoji} {name}"

    @property
    def place_text(self) -> str:
        return f"**{self.game}** · {self.map_name}"

    def render(self, seed: RaidSeed, page=None, command: Optional[str] = None):
        url, file = self.bot.images.thumbnail(seed)
        embed = embeds.seed_embed(
            seed,
            game=self.game or "",
            map_name=self.map_name or "",
            emojis=self.bot.tera_emojis,
            thumbnail_url=url,
            page=page,
            command=command,
        )
        return embed, ([file] if file else [])

    async def show(
        self,
        interaction: discord.Interaction,
        view: "SessionView",
        embed: discord.Embed,
        attachments: Optional[List[discord.File]] = None,
    ) -> None:
        """Swap the menu message to a new step."""
        if self.view is not None and self.view is not view:
            self.view.stop()
        self.view = view
        self.last_interaction = interaction
        await interaction.response.edit_message(embed=embed, view=view, attachments=attachments or [])


class SessionView(discord.ui.View):
    def __init__(self, session: Session):
        super().__init__(timeout=MENU_TIMEOUT)
        self.session = session

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.session.owner_id:
            return True
        await interaction.response.send_message(
            embed=embeds.error("Not your menu", "Start your own with `/search`, `/rewards` or `/randomshiny`."),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        if self.session.view is not self:
            return
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.session.last_interaction is not None:
                await self.session.last_interaction.edit_original_response(view=self)
            elif self.session.message is not None:
                await self.session.message.edit(view=self)
        except discord.HTTPException:
            pass  # message deleted or too old to edit; nothing to do

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        log.exception("Menu error", exc_info=error)
        embed = embeds.error("Something went wrong", "That didn't work. Please try the command again.")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            pass


# ---- step 1: game and map -------------------------------------------------


class GameSelect(discord.ui.Select):
    def __init__(self, session: Session):
        options = [
            discord.SelectOption(label=g, emoji=GAME_EMOJI[g], value=g, default=session.game == g) for g in GAMES
        ]
        super().__init__(placeholder="Choose the game…", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: WhereView = self.view  # type: ignore[assignment]
        view.session.game = self.values[0]
        await view.advance(interaction)


class MapSelect(discord.ui.Select):
    def __init__(self, session: Session):
        options = [
            discord.SelectOption(label=m, emoji=MAP_EMOJI[m], value=m, default=session.map_name == m) for m in MAPS
        ]
        super().__init__(placeholder="Choose the map…", options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: WhereView = self.view  # type: ignore[assignment]
        view.session.map_name = self.values[0]
        await view.advance(interaction)


def loading_note(bot: "SeedBot") -> str:
    if not bot.store.building:
        return ""
    return "\nThe bot is still reading its seed files, so more may show up in a few minutes."


class WhereView(SessionView):
    def __init__(self, session: Session):
        super().__init__(session)
        self.add_item(GameSelect(session))
        self.add_item(MapSelect(session))

    def embed(self, problem: Optional[str] = None) -> discord.Embed:
        s = self.session
        embed = embeds.simple(s.title, "Pick the **game** and the **map** you want seeds for.")
        embed.add_field(name="Game", value=s.game or "Not chosen yet", inline=True)
        embed.add_field(name="Map", value=s.map_name or "Not chosen yet", inline=True)
        if problem:
            embed.color = embeds.ERROR
            embed.add_field(name="⚠️ Can't use that one", value=problem, inline=False)
        embed.set_footer(text="Step 1 · Menus switch off after 5 minutes without a click")
        return embed

    async def advance(self, interaction: discord.Interaction) -> None:
        s = self.session
        if not (s.game and s.map_name):
            view = WhereView(s)
            await s.show(interaction, view, view.embed())
            return
        index = s.bot.store.current()
        place = index.place(s.game, s.map_name) if index is not None else None
        if place is None or place.count == 0:
            problem = f"There are no seeds for {s.game} · {s.map_name} yet. Try another map." + loading_note(s.bot)
            await s.show(interaction, WhereView(s), self.embed(problem))
            return
        s.place = place
        await next_step(s, interaction)


async def next_step(s: Session, interaction: discord.Interaction) -> None:
    assert s.place is not None
    if s.mode == "search":
        view = NameView(s)
        await s.show(interaction, view, view.embed())
    elif s.mode == "rewards":
        categories = s.place.categories()
        if len(categories) == 1:
            view = RewardFilterView(s, categories[0][0])
            await view.prepare()
            await s.show(interaction, view, view.embed())
            return
        view = RewardView(s, categories)
        await s.show(interaction, view, view.embed())
    else:
        shinies = s.place.shinies()
        if not await asyncio.to_thread(lambda: shinies.count):
            view = WhereView(s)
            await s.show(interaction, view, view.embed(f"No shiny raids in the {s.game} · {s.map_name} lists."))
            return
        await RandomShinyView(s, shinies).show_pick(interaction)


class StartOverButton(discord.ui.Button):
    def __init__(self, row: int = 4):
        super().__init__(label="Change game/map", emoji="↩️", style=discord.ButtonStyle.secondary, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        s: Session = self.view.session  # type: ignore[union-attr]
        view = WhereView(s)
        await s.show(interaction, view, view.embed())


# ---- filters shared by the Pokémon and reward searches ----------------------------


class TeraSelect(discord.ui.Select):
    def __init__(self, types: List[str], chosen: Optional[str], emojis: Dict[str, str], row: int = 0):
        options = [discord.SelectOption(label="Any Tera Type", value="__any__", default=chosen is None)]
        for t in types[:24]:
            emoji = None
            if t in emojis:
                try:
                    emoji = discord.PartialEmoji.from_str(emojis[t])
                except Exception:
                    emoji = None
            options.append(discord.SelectOption(label=t, value=t, emoji=emoji, default=chosen == t))
        super().__init__(placeholder="Tera Type", options=options, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        view.tera = None if self.values[0] == "__any__" else self.values[0]  # type: ignore[union-attr]
        await view.refresh(interaction)  # type: ignore[union-attr]


class ShinySelect(discord.ui.Select):
    CHOICES = {"any": ("Shiny or not", None), "yes": ("Shiny only ✨", True), "no": ("Not shiny", False)}

    def __init__(self, chosen: Optional[bool], row: int = 1):
        options = [
            discord.SelectOption(label=label, value=key, default=value == chosen)
            for key, (label, value) in self.CHOICES.items()
        ]
        super().__init__(placeholder="Shiny?", options=options, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        view.shiny = self.CHOICES[self.values[0]][1]  # type: ignore[union-attr]
        await view.refresh(interaction)  # type: ignore[union-attr]


class StarsSelect(discord.ui.Select):
    def __init__(self, levels: List[int], chosen: Optional[int], row: int = 2):
        options = [discord.SelectOption(label="Any star level", value="0", default=chosen is None)]
        options += [
            discord.SelectOption(label=f"{n}★ raids", value=str(n), default=chosen == n) for n in levels[:24]
        ]
        super().__init__(placeholder="Star level", options=options, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        value = int(self.values[0])
        view.stars = value or None  # type: ignore[union-attr]
        await view.refresh(interaction)  # type: ignore[union-attr]


def matching(combos: List[Combo], tera: Optional[str], shiny: Optional[bool], stars: Optional[int]) -> int:
    return sum(
        c.raids for c in combos
        if (tera is None or c.tera == tera) and (shiny is None or c.shiny == shiny)
        and (stars is None or c.stars == stars)
    )


# ---- step 2a: Pokémon name ---------------------------------------------------


class NameModal(discord.ui.Modal, title="Which Pokémon?"):
    name = discord.ui.TextInput(label="Pokémon name", placeholder="e.g. Tinkaton", max_length=40)

    def __init__(self, session: Session):
        super().__init__()
        self.session = session

    async def on_submit(self, interaction: discord.Interaction) -> None:
        s = self.session
        assert s.place is not None
        query = str(self.name.value).strip()
        species = s.place.match_species(query)
        if not species:
            close = difflib.get_close_matches(query.title(), s.place.species(), n=5, cutoff=0.5)
            hint = f"Did you mean: {', '.join(close)}?" if close else "Check the spelling and try again."
            view = NameView(s)
            await s.show(interaction, view, view.embed(problem=f"No **{query}** in {s.place_text}. {hint}"))
            return
        view = FilterView(s, species)
        await s.show(interaction, view, view.embed())


class NameView(SessionView):
    def __init__(self, session: Session):
        super().__init__(session)
        self.add_item(StartOverButton(row=0))

    def embed(self, problem: Optional[str] = None) -> discord.Embed:
        s = self.session
        assert s.place is not None
        combos = s.place.combos()
        total = sum(c.raids for c in combos)
        species = len({c.species for c in combos})
        embed = embeds.simple(
            s.title,
            f"{s.place_text} has **{total:,}** raids across **{species}** Pokémon.\n"
            "Press **Type a Pokémon name** and enter the one you want.",
        )
        if problem:
            embed.color = embeds.WARN
            embed.add_field(name="No luck", value=problem, inline=False)
        embed.set_footer(text="Step 2 of 3")
        return embed

    @discord.ui.button(label="Type a Pokémon name", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def type_name(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(NameModal(self.session))


class FilterView(SessionView):
    def __init__(self, session: Session, species: List[str], tera: Optional[str] = None,
                 shiny: Optional[bool] = None, stars: Optional[int] = None):
        super().__init__(session)
        assert session.place is not None
        self.species = species
        self.tera = tera
        self.shiny = shiny
        self.stars = stars
        self.combos = session.place.combos(species=species)
        types = sorted({c.tera for c in self.combos if c.tera})
        if len(types) > 1:
            self.add_item(TeraSelect(types, tera, session.bot.tera_emojis, row=0))
        if len({c.shiny for c in self.combos}) > 1:
            self.add_item(ShinySelect(shiny, row=1))
        levels = sorted({c.stars for c in self.combos if c.stars})
        if len(levels) > 1:
            self.add_item(StarsSelect(levels, stars, row=2))
        count = self.count
        show = discord.ui.Button(
            label=f"Show {count:,} result{'s' if count != 1 else ''}" if count else "No matches",
            emoji="📋", style=discord.ButtonStyle.success, disabled=count == 0, row=3,
        )
        show.callback = self.show_results  # type: ignore[assignment]
        self.add_item(show)
        again = discord.ui.Button(label="Different Pokémon", emoji="✏️", style=discord.ButtonStyle.secondary, row=3)
        again.callback = self.different  # type: ignore[assignment]
        self.add_item(again)
        self.add_item(StartOverButton(row=3))

    @property
    def count(self) -> int:
        return matching(self.combos, self.tera, self.shiny, self.stars)

    def results(self) -> ResultSet:
        assert self.session.place is not None
        return self.session.place.by_species(self.species).narrow(self.tera, self.shiny, self.stars)

    def embed(self) -> discord.Embed:
        s = self.session
        total = sum(c.raids for c in self.combos)
        shown = ", ".join(self.species[:10]) + (f" and {len(self.species) - 10} more" if len(self.species) > 10 else "")
        embed = embeds.simple(
            s.title,
            f"Found **{total:,}** raids for **{shown}** in {s.place_text}.\n"
            "Narrow it down if you like, then press **Show results**.",
        )
        embed.add_field(name="Tera Type", value=self.tera or "Any", inline=True)
        shiny_text = {None: "Shiny or not", True: "Shiny only", False: "Not shiny"}[self.shiny]
        embed.add_field(name="Shiny", value=shiny_text, inline=True)
        embed.add_field(name="Stars", value=f"{self.stars}★" if self.stars else "Any", inline=True)
        embed.add_field(name="Matches", value=f"{self.count:,}", inline=True)
        embed.set_footer(text="Step 3 of 3")
        return embed

    async def refresh(self, interaction: discord.Interaction) -> None:
        view = FilterView(self.session, self.species, self.tera, self.shiny, self.stars)
        await self.session.show(interaction, view, view.embed())

    async def show_results(self, interaction: discord.Interaction) -> None:
        await ResultsView(self.session, self.results(), self.count).show_page(interaction, 0)

    async def different(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NameModal(self.session))


# ---- step 2b: reward ---------------------------------------------------------


class CategorySelect(discord.ui.Select):
    def __init__(self, categories: List[Tuple[str, int]]):
        options = [
            discord.SelectOption(
                label=embeds.clip((name or "Other rewards").title(), 100),
                description=f"{count:,} raids",
                value=str(i),
            )
            for i, (name, count) in enumerate(categories[:25])
        ]
        super().__init__(placeholder="Choose a reward list…", options=options, row=0)
        self.categories = categories

    async def callback(self, interaction: discord.Interaction) -> None:
        view: RewardView = self.view  # type: ignore[assignment]
        filters = RewardFilterView(view.session, self.categories[int(self.values[0])][0])
        await filters.prepare()
        await view.session.show(interaction, filters, filters.embed())


class RewardView(SessionView):
    def __init__(self, session: Session, categories: List[Tuple[str, int]]):
        super().__init__(session)
        self.categories = categories
        self.add_item(CategorySelect(categories))
        self.add_item(StartOverButton(row=1))

    def embed(self) -> discord.Embed:
        s = self.session
        lines = [f"**{(name or 'Other rewards').title()}**: {count:,} raids" for name, count in self.categories[:25]]
        embed = embeds.simple(
            s.title, embeds.clip(f"Pick a reward list for {s.place_text}.\n\n" + "\n".join(lines), 4000)
        )
        embed.set_footer(text="Step 2 of 3")
        return embed


class ItemSelect(discord.ui.Select):
    def __init__(self, items: List[str], chosen: Optional[str], row: int = 0):
        options = [discord.SelectOption(label="Any item", value="__any__", default=chosen is None)]
        options += [
            discord.SelectOption(label=embeds.clip(item, 100), value=str(i), default=chosen == item)
            for i, item in enumerate(items[:24])
        ]
        super().__init__(placeholder="Item you want", options=options, row=row)
        self.items = items

    async def callback(self, interaction: discord.Interaction) -> None:
        view: RewardFilterView = self.view  # type: ignore[assignment]
        view.item = None if self.values[0] == "__any__" else self.items[int(self.values[0])]
        await view.refresh(interaction)


class ItemModal(discord.ui.Modal, title="Which item?"):
    item = discord.ui.TextInput(label="Item name (or part of it)", placeholder="e.g. Adamant Mint", max_length=60)

    def __init__(self, view: "RewardFilterView"):
        super().__init__()
        self.filters = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wanted = str(self.item.value).strip().lower()
        names = [name for name, _ in self.filters.items]
        exact = [n for n in names if n.lower() == wanted]
        partial = [n for n in names if wanted and wanted in n.lower()]
        self.filters.item = (exact or partial or [None])[0]
        problem = None if self.filters.item else f"No raids in this list drop **{self.item.value}**."
        await self.filters.refresh(interaction, problem)


class RewardFilterView(SessionView):
    def __init__(self, session: Session, category: str, item: Optional[str] = None,
                 tera: Optional[str] = None, stars: Optional[int] = None,
                 items: Optional[List[Tuple[str, int]]] = None):
        super().__init__(session)
        assert session.place is not None
        self.category = category
        self.item = item
        self.tera = tera
        self.stars = stars
        self.shiny: Optional[bool] = None
        self.items = items or []
        self.combos = session.place.combos(category=category)
        self.count = matching(self.combos, tera, None, stars)

    async def prepare(self) -> None:
        """Look up which items this list drops and how many raids match (in a worker thread)."""
        place = self.session.place
        assert place is not None
        if not self.items:
            self.items = await asyncio.to_thread(place.reward_items, self.category)
        if self.item:
            results = self.results()
            self.count = await asyncio.to_thread(lambda: results.count)
        self._add_items()

    def _add_items(self) -> None:
        names = [name for name, _ in self.items]
        if names:
            self.add_item(ItemSelect(names, self.item, row=0))
        types = sorted({c.tera for c in self.combos if c.tera})
        if len(types) > 1:
            self.add_item(TeraSelect(types, self.tera, self.session.bot.tera_emojis, row=1))
        levels = sorted({c.stars for c in self.combos if c.stars})
        if len(levels) > 1:
            self.add_item(StarsSelect(levels, self.stars, row=2))
        show = discord.ui.Button(
            label=f"Show {self.count:,} result{'s' if self.count != 1 else ''}" if self.count else "No matches",
            emoji="📋", style=discord.ButtonStyle.success, disabled=self.count == 0, row=3,
        )
        show.callback = self.show_results  # type: ignore[assignment]
        self.add_item(show)
        if len(names) > 24:
            typed = discord.ui.Button(label="Type an item", emoji="✏️", style=discord.ButtonStyle.secondary, row=3)
            typed.callback = self.type_item  # type: ignore[assignment]
            self.add_item(typed)
        self.add_item(StartOverButton(row=3))

    def results(self) -> ResultSet:
        assert self.session.place is not None
        return self.session.place.by_category(self.category, self.item).narrow(self.tera, None, self.stars)

    def embed(self, problem: Optional[str] = None) -> discord.Embed:
        s = self.session
        name = (self.category or "other rewards").title()
        text = f"**{name}** raids in {s.place_text}."
        if self.item:
            text += f"\nRaids that drop the most **{self.item}** come first."
        else:
            text += "\nPick the item you want to see the raids that drop the most of it."
        embed = embeds.simple(s.title, text)
        embed.add_field(name="Item", value=self.item or "Any", inline=True)
        embed.add_field(name="Tera Type", value=self.tera or "Any", inline=True)
        embed.add_field(name="Stars", value=f"{self.stars}★" if self.stars else "Any", inline=True)
        embed.add_field(name="Matches", value=f"{self.count:,}", inline=True)
        if problem:
            embed.color = embeds.WARN
            embed.add_field(name="No luck", value=problem, inline=False)
        embed.set_footer(text="Step 3 of 3")
        return embed

    async def refresh(self, interaction: discord.Interaction, problem: Optional[str] = None) -> None:
        view = RewardFilterView(self.session, self.category, self.item, self.tera, self.stars, self.items)
        await view.prepare()
        await self.session.show(interaction, view, view.embed(problem))

    async def type_item(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ItemModal(self))

    async def show_results(self, interaction: discord.Interaction) -> None:
        await ResultsView(self.session, self.results(), self.count).show_page(interaction, 0)


# ---- results -------------------------------------------------------------------


async def send_raid_command(s: Session, interaction: discord.Interaction, seed: RaidSeed) -> None:
    command = raid_command(seed, s.bot.settings.raid_bot_prefix)
    if command is None:
        embed = embeds.error(
            "No raid command for this one",
            f"This raid's difficulty (`{seed.difficulty or 'missing'}`) isn't a 1-7★ level, "
            "so a raid bot wouldn't accept it.",
        )
    else:
        embed = embeds.simple(
            "📋 Raid request command",
            f"```{command}```Copy this and paste it in your raid bot's channel.",
            embeds.OK,
        )
        embed.set_footer(text="Format: ra <seed> <difficulty> <story progress>")
    await interaction.response.send_message(embed=embed, ephemeral=True)


class ResultsView(SessionView):
    def __init__(self, session: Session, results: ResultSet, total: int, page: int = 0,
                 current: Optional[RaidSeed] = None):
        super().__init__(session)
        self.results = results
        self.total = total
        self.page = page
        self.current = current
        last = total - 1
        self.first.disabled = self.prev.disabled = page <= 0
        self.next.disabled = self.last.disabled = page >= last
        self.add_item(StartOverButton(row=1))

    async def show_page(self, interaction: discord.Interaction, page: int) -> None:
        page = max(0, min(page, self.total - 1))
        try:
            seed = await asyncio.to_thread(self.results.get, page)
        except IndexError:
            # The seed lists changed under us; start this search again from the top.
            page, seed = 0, await asyncio.to_thread(self.results.get, 0)
        view = ResultsView(self.session, self.results, self.total, page, seed)
        embed, files = self.session.render(seed, page=(page + 1, self.total))
        await self.session.show(interaction, view, embed, files)

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary, row=0)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, 0)

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.primary, row=0)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, self.page - 1)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.primary, row=0)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, self.page + 1)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, self.total - 1)

    @discord.ui.button(label="Raid command", emoji="📋", style=discord.ButtonStyle.success, row=1)
    async def command(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.current is not None:
            await send_raid_command(self.session, interaction, self.current)


class RandomShinyView(SessionView):
    def __init__(self, session: Session, shinies: ResultSet, current: Optional[RaidSeed] = None):
        super().__init__(session)
        self.shinies = shinies
        self.current = current
        self.add_item(StartOverButton(row=0))

    async def show_pick(self, interaction: discord.Interaction) -> None:
        pick = await asyncio.to_thread(self.shinies.random, self.current)
        if pick is None:
            view = WhereView(self.session)
            await self.session.show(interaction, view, view.embed("No shiny raids here any more."))
            return
        view = RandomShinyView(self.session, self.shinies, pick)
        embed, files = self.session.render(pick)
        total = await asyncio.to_thread(lambda: self.shinies.count)
        embed.set_footer(text=f"One of {total:,} shiny raids in {self.session.game} · {self.session.map_name}")
        await self.session.show(interaction, view, embed, files)

    @discord.ui.button(label="Reroll", emoji="🎲", style=discord.ButtonStyle.primary, row=0)
    async def reroll(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_pick(interaction)

    @discord.ui.button(label="Raid command", emoji="📋", style=discord.ButtonStyle.success, row=0)
    async def command(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.current is not None:
            await send_raid_command(self.session, interaction, self.current)


# ---- entry point ---------------------------------------------------------------


async def start(bot: "SeedBot", ctx, mode: str) -> None:
    """Open a private menu for ``ctx.author``."""
    summary = bot.store.summary()
    if not any(count for maps in summary.values() for count in maps.values()):
        if bot.store.building:
            embed = embeds.error(
                "Still loading",
                "The bot is reading its seed files for the first time. Try again in a few minutes.",
            )
        else:
            embed = embeds.error(
                "No seed lists loaded",
                "The bot doesn't have any raid seed files yet, so there's nothing to search. "
                "The bot owner needs to add them (see the README).",
            )
        await ctx.send(embed=embed, ephemeral=True)
        return

    session = Session(bot=bot, owner_id=ctx.author.id, mode=mode)
    view = WhereView(session)
    session.view = view
    embed = view.embed()

    if ctx.interaction is not None:
        await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        session.last_interaction = ctx.interaction
        return

    try:
        session.message = await ctx.author.send(embed=embed, view=view)
    except discord.Forbidden:
        await ctx.reply(
            embed=embeds.error(
                "I can't DM you",
                "Turn on **Direct Messages** from server members (Server name ▸ Privacy Settings), "
                f"or use `/{mode}` instead and the menu will appear right here, only visible to you.",
            ),
            mention_author=False,
        )
        return
    if ctx.guild is not None:
        await ctx.reply(
            embed=embeds.simple("📬 Check your DMs", f"I sent you the **{MODES[mode][1]}** menu.", embeds.OK),
            mention_author=False,
        )
