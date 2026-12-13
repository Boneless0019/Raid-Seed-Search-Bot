"""The step-by-step menus (dropdowns, buttons and pop-up forms).

Every search happens in one private message that updates in place:
pick game and map -> pick what you're after -> browse results.
From a slash command the message is only visible to you; from a ``!`` command
it's sent to your DMs.
"""

from __future__ import annotations

import difflib
import logging
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, List, Optional

import discord

from . import embeds
from .data import GAMES, MAPS, DataInvalid, DataMissing, RaidSeed, filter_seeds, find_by_name, find_by_reward, reward_options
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
    seeds: List[RaidSeed] = field(default_factory=list)
    message: Optional[discord.Message] = None
    last_interaction: Optional[discord.Interaction] = None
    view: Optional[discord.ui.View] = None

    @property
    def title(self) -> str:
        emoji, name = MODES[self.mode]
        return f"{emoji} {name}"

    @property
    def place(self) -> str:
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
        try:
            s.seeds = s.bot.store.load(s.game, s.map_name)
        except DataMissing:
            problem = f"There's no seed list for {s.game} · {s.map_name} yet. Try another map."
            await s.show(interaction, WhereView(s), self.embed(problem))
            return
        except DataInvalid as exc:
            log.error("Bad seed file: %s", exc)
            problem = f"The seed list for {s.game} · {s.map_name} couldn't be read. Let the bot owner know."
            await s.show(interaction, WhereView(s), self.embed(problem))
            return
        if not s.seeds:
            await s.show(interaction, WhereView(s), self.embed(f"The {s.game} · {s.map_name} list is empty."))
            return
        await next_step(s, interaction)


async def next_step(s: Session, interaction: discord.Interaction) -> None:
    if s.mode == "search":
        view = NameView(s)
        await s.show(interaction, view, view.embed())
    elif s.mode == "rewards":
        view = RewardView(s)
        await s.show(interaction, view, view.embed())
    else:
        shinies = [seed for seed in s.seeds if seed.shiny]
        if not shinies:
            view = WhereView(s)
            await s.show(interaction, view, view.embed(f"No shiny raids in the {s.game} · {s.map_name} list."))
            return
        view = RandomShinyView(s, shinies)
        await view.show_pick(interaction)


class StartOverButton(discord.ui.Button):
    def __init__(self, row: int = 4):
        super().__init__(label="Change game/map", emoji="↩️", style=discord.ButtonStyle.secondary, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        s: Session = self.view.session  # type: ignore[union-attr]
        view = WhereView(s)
        await s.show(interaction, view, view.embed())


# ---- step 2a: Pokémon name ---------------------------------------------------


class NameModal(discord.ui.Modal, title="Which Pokémon?"):
    name = discord.ui.TextInput(label="Pokémon name", placeholder="e.g. Pikachu", max_length=40)

    def __init__(self, session: Session):
        super().__init__()
        self.session = session

    async def on_submit(self, interaction: discord.Interaction) -> None:
        s = self.session
        query = str(self.name.value).strip()
        matches = find_by_name(s.seeds, query)
        if not matches:
            species = sorted({seed.pokemon for seed in s.seeds})
            close = difflib.get_close_matches(query.title(), species, n=5, cutoff=0.5)
            hint = f"Did you mean: {', '.join(close)}?" if close else "Check the spelling and try again."
            view = NameView(s)
            await s.show(interaction, view, view.embed(problem=f"No **{query}** in {s.place}. {hint}"))
            return
        view = FilterView(s, matches, query)
        await s.show(interaction, view, view.embed())


class NameView(SessionView):
    def __init__(self, session: Session):
        super().__init__(session)
        self.add_item(StartOverButton(row=0))

    def embed(self, problem: Optional[str] = None) -> discord.Embed:
        s = self.session
        species = len({seed.pokemon for seed in s.seeds})
        embed = embeds.simple(
            s.title,
            f"{s.place} has **{len(s.seeds)}** raids across **{species}** Pokémon.\n"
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


class TeraSelect(discord.ui.Select):
    def __init__(self, types: List[str], chosen: Optional[str], emojis: Dict[str, str]):
        options = [discord.SelectOption(label="Any Tera Type", value="__any__", default=chosen is None)]
        for t in types[:24]:
            emoji = None
            if t in emojis:
                try:
                    emoji = discord.PartialEmoji.from_str(emojis[t])
                except Exception:
                    emoji = None
            options.append(discord.SelectOption(label=t, value=t, emoji=emoji, default=chosen == t))
        super().__init__(placeholder="Tera Type", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: FilterView = self.view  # type: ignore[assignment]
        view.tera = None if self.values[0] == "__any__" else self.values[0]
        await view.refresh(interaction)


class ShinySelect(discord.ui.Select):
    CHOICES = {"any": ("Shiny or not", None), "yes": ("Shiny only ✨", True), "no": ("Not shiny", False)}

    def __init__(self, chosen: Optional[bool]):
        options = [
            discord.SelectOption(label=label, value=key, default=value == chosen)
            for key, (label, value) in self.CHOICES.items()
        ]
        super().__init__(placeholder="Shiny?", options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: FilterView = self.view  # type: ignore[assignment]
        view.shiny = self.CHOICES[self.values[0]][1]
        await view.refresh(interaction)


class FilterView(SessionView):
    def __init__(self, session: Session, matches: List[RaidSeed], query: str,
                 tera: Optional[str] = None, shiny: Optional[bool] = None):
        super().__init__(session)
        self.matches = matches
        self.query = query
        self.tera = tera
        self.shiny = shiny
        types = sorted({m.tera for m in matches if m.tera})
        if len(types) > 1:
            self.add_item(TeraSelect(types, tera, session.bot.tera_emojis))
        if len({m.shiny for m in matches}) > 1:
            self.add_item(ShinySelect(shiny))
        count = len(self.results)
        show = discord.ui.Button(
            label=f"Show {count} result{'s' if count != 1 else ''}" if count else "No matches",
            emoji="📋",
            style=discord.ButtonStyle.success,
            disabled=count == 0,
            row=2,
        )
        show.callback = self.show_results  # type: ignore[assignment]
        self.add_item(show)
        again = discord.ui.Button(label="Different Pokémon", emoji="✏️", style=discord.ButtonStyle.secondary, row=2)
        again.callback = self.different  # type: ignore[assignment]
        self.add_item(again)
        self.add_item(StartOverButton(row=2))

    @property
    def results(self) -> List[RaidSeed]:
        return filter_seeds(self.matches, tera=self.tera, shiny=self.shiny)

    def embed(self) -> discord.Embed:
        s = self.session
        names = sorted({m.pokemon for m in self.matches})
        shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
        embed = embeds.simple(
            s.title,
            f"Found **{len(self.matches)}** raids for **{shown}** in {s.place}.\n"
            "Narrow it down if you like, then press **Show results**.",
        )
        embed.add_field(name="Tera Type", value=self.tera or "Any", inline=True)
        shiny_text = {None: "Shiny or not", True: "Shiny only", False: "Not shiny"}[self.shiny]
        embed.add_field(name="Shiny", value=shiny_text, inline=True)
        embed.add_field(name="Matches", value=str(len(self.results)), inline=True)
        embed.set_footer(text="Step 3 of 3")
        return embed

    async def refresh(self, interaction: discord.Interaction) -> None:
        view = FilterView(self.session, self.matches, self.query, self.tera, self.shiny)
        await self.session.show(interaction, view, view.embed())

    async def show_results(self, interaction: discord.Interaction) -> None:
        await ResultsView(self.session, self.results).show_page(interaction, 0)

    async def different(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NameModal(self.session))


# ---- step 2b: reward ---------------------------------------------------------


class RewardModal(discord.ui.Modal, title="Which reward?"):
    reward = discord.ui.TextInput(label="Reward (or part of it)", placeholder="e.g. Ability Patch", max_length=100)

    def __init__(self, session: Session):
        super().__init__()
        self.session = session

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await show_reward_results(self.session, interaction, str(self.reward.value))


class RewardSelect(discord.ui.Select):
    def __init__(self, rewards: List[str]):
        options = [
            discord.SelectOption(label=embeds.clip(r, 100), value=str(i)) for i, r in enumerate(rewards[:25])
        ]
        super().__init__(placeholder="Choose a reward…", options=options, row=0)
        self.rewards = rewards

    async def callback(self, interaction: discord.Interaction) -> None:
        view: RewardView = self.view  # type: ignore[assignment]
        await show_reward_results(view.session, interaction, self.rewards[int(self.values[0])], exact=True)


async def show_reward_results(s: Session, interaction: discord.Interaction, reward: str, exact: bool = False) -> None:
    results = [seed for seed in s.seeds if seed.rewards == reward] if exact else find_by_reward(s.seeds, reward)
    if not results:
        view = RewardView(s)
        await s.show(interaction, view, view.embed(problem=f"No raids with **{reward}** in {s.place}."))
        return
    await ResultsView(s, results).show_page(interaction, 0)


class RewardView(SessionView):
    def __init__(self, session: Session):
        super().__init__(session)
        self.rewards = reward_options(session.seeds)
        if 0 < len(self.rewards) <= 25:
            self.add_item(RewardSelect(self.rewards))
        else:
            button = discord.ui.Button(label="Type a reward", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
            button.callback = self.type_reward  # type: ignore[assignment]
            self.add_item(button)
        self.add_item(StartOverButton(row=1))

    def embed(self, problem: Optional[str] = None) -> discord.Embed:
        s = self.session
        if 0 < len(self.rewards) <= 25:
            text = f"Pick a reward from the list to see every raid in {s.place} that gives it."
        else:
            preview = ", ".join(self.rewards[:15])
            more = f" and {len(self.rewards) - 15} more" if len(self.rewards) > 15 else ""
            text = (
                f"{s.place} has **{len(self.rewards)}** rewards, e.g. {preview}{more}.\n"
                "Press **Type a reward** and enter the one you want (part of the name is fine)."
            )
        embed = embeds.simple(s.title, embeds.clip(text, 4000))
        if problem:
            embed.color = embeds.WARN
            embed.add_field(name="No luck", value=problem, inline=False)
        embed.set_footer(text="Step 2 of 2")
        return embed

    async def type_reward(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(RewardModal(self.session))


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
    def __init__(self, session: Session, results: List[RaidSeed], page: int = 0):
        super().__init__(session)
        self.results = results
        self.page = page
        last = len(results) - 1
        self.first.disabled = self.prev.disabled = page <= 0
        self.next.disabled = self.last.disabled = page >= last
        self.add_item(StartOverButton(row=1))

    async def show_page(self, interaction: discord.Interaction, page: int) -> None:
        page = max(0, min(page, len(self.results) - 1))
        view = ResultsView(self.session, self.results, page)
        embed, files = self.session.render(self.results[page], page=(page + 1, len(self.results)))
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
        await self.show_page(interaction, len(self.results) - 1)

    @discord.ui.button(label="Raid command", emoji="📋", style=discord.ButtonStyle.success, row=1)
    async def command(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_raid_command(self.session, interaction, self.results[self.page])


class RandomShinyView(SessionView):
    def __init__(self, session: Session, shinies: List[RaidSeed], current: Optional[RaidSeed] = None):
        super().__init__(session)
        self.shinies = shinies
        self.current = current
        self.add_item(StartOverButton(row=0))

    async def show_pick(self, interaction: discord.Interaction) -> None:
        choices = [s for s in self.shinies if s is not self.current] or self.shinies
        pick = random.choice(choices)
        view = RandomShinyView(self.session, self.shinies, pick)
        embed, files = self.session.render(pick)
        embed.set_footer(text=f"One of {len(self.shinies)} shiny raids in {self.session.game} · {self.session.map_name}")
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
        await ctx.send(
            embed=embeds.error(
                "No seed lists loaded",
                "The bot doesn't have any raid seed files yet, so there's nothing to search. "
                "The bot owner needs to add them (see the README).",
            ),
            ephemeral=True,
        )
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
