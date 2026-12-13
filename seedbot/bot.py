"""The Discord bot: commands, startup and error handling."""

from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from . import __version__, embeds, views
from .config import BASE_DIR, Settings
from .data import SeedStore

log = logging.getLogger(__name__)

# View Channels, Send Messages, Send Messages in Threads, Embed Links,
# Attach Files, Read Message History, Use External Emojis.
INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    send_messages_in_threads=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    use_external_emojis=True,
)

COMMANDS = [
    ("search", "Find raid seeds for a Pokémon. You pick the game and map, type the Pokémon, and filter by Tera Type and shiny."),
    ("rewards", "Pick a reward and browse every raid that gives it."),
    ("randomshiny", "Get a random shiny raid. Reroll as many times as you like."),
    ("info", "What this bot does and where the code lives."),
    ("invite", "A link to add the bot to another server."),
    ("help", "This list."),
]


class SeedBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        # Only needed for "!" commands; slash commands work without it.
        intents.message_content = settings.enable_prefix_commands
        prefix = (
            commands.when_mentioned_or(settings.prefix)
            if settings.enable_prefix_commands
            else commands.when_mentioned
        )
        super().__init__(command_prefix=prefix, intents=intents, help_command=None)
        self.settings = settings
        self.store = SeedStore(settings.data_dir, legacy_dir=settings.legacy_data_dir)
        self.images = embeds.Images(settings.images_dir, settings.sprite_url_template)
        self.tera_emojis = embeds.load_tera_emojis(BASE_DIR / "tera_emojis.json")

    async def setup_hook(self) -> None:
        await self.add_cog(SeedCommands(self))
        self.tree.on_error = self.on_app_command_error
        if not self.settings.sync_commands:
            return
        if self.settings.dev_guild_id:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash commands to test server %s", len(synced), self.settings.dev_guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d slash commands (new servers can take up to an hour to see them)", len(synced))

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Logged in as %s (ID %s) in %d server(s)", self.user, self.user.id, len(self.guilds))
        summary = self.store.summary()
        for game, maps in summary.items():
            parts = [f"{m}: {c if c is not None else 'missing'}" for m, c in maps.items()]
            log.info("%s seed lists -> %s", game, ", ".join(parts))
        if not any(c for maps in summary.values() for c in maps.values()):
            log.warning(
                "No seed files found. Put them in %s/<Game>/<map>.json (see README).", self.settings.data_dir
            )
        await self.change_presence(activity=discord.Game(name="/search for raid seeds"))

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(
                embed=embeds.error("Slow down", f"Try again in {error.retry_after:.0f}s."), ephemeral=True
            )
            return
        log.exception("Command error", exc_info=error)
        await ctx.send(embed=embeds.error("Something went wrong", "Please try again in a moment."), ephemeral=True)

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            embed = embeds.error("Slow down", f"Try again in {error.retry_after:.0f}s.")
        else:
            log.exception("Slash command error", exc_info=error)
            embed = embeds.error("Something went wrong", "Please try again in a moment.")
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


class SeedCommands(commands.Cog, name="Seed Search"):
    def __init__(self, bot: SeedBot):
        self.bot = bot

    @property
    def prefix(self) -> Optional[str]:
        return self.bot.settings.prefix if self.bot.settings.enable_prefix_commands else None

    @commands.hybrid_command(name="search", description="Find raid seeds for a Pokémon")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def search(self, ctx: commands.Context) -> None:
        await views.start(self.bot, ctx, "search")

    @commands.hybrid_command(name="rewards", description="Browse raid seeds by reward")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def rewards(self, ctx: commands.Context) -> None:
        await views.start(self.bot, ctx, "rewards")

    @commands.hybrid_command(name="randomshiny", description="Get a random shiny raid seed")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def randomshiny(self, ctx: commands.Context) -> None:
        await views.start(self.bot, ctx, "randomshiny")

    @commands.hybrid_command(name="help", description="How to use Rotom's Seed Search")
    async def help(self, ctx: commands.Context) -> None:
        embed = embeds.simple(
            "📖 Rotom's Seed Search — Commands",
            embeds.command_list(COMMANDS, slash=True, prefix=self.prefix),
        )
        embed.set_footer(text="Menus open privately: only you can see them.")
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="info", description="About Rotom's Seed Search")
    async def info(self, ctx: commands.Context) -> None:
        embed = embeds.simple(
            "⚡ Welcome to Rotom's Seed Search!",
            "Find Tera Raid seeds for **Pokémon Scarlet & Violet** across Paldea, Kitakami and Blueberry "
            "Academy, then copy a ready-made raid request command for your raid bot.",
        )
        embed.add_field(name="How to use it", value=embeds.command_list(COMMANDS[:3], slash=True, prefix=self.prefix), inline=False)
        summary = self.bot.store.summary()
        lines = []
        for game, maps in summary.items():
            counts = [f"{m} {c}" if c is not None else f"{m} —" for m, c in maps.items()]
            lines.append(f"**{game}:** " + " · ".join(counts))
        embed.add_field(name="Raids loaded", value="\n".join(lines), inline=False)
        if self.bot.settings.github_url:
            embed.add_field(name="Source code", value=f"[GitHub]({self.bot.settings.github_url})", inline=True)
        embed.set_footer(text=f"Version {__version__}")
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="invite", description="Add Rotom's Seed Search to another server")
    async def invite(self, ctx: commands.Context) -> None:
        assert self.bot.user is not None
        link = discord.utils.oauth_url(
            self.bot.user.id, permissions=INVITE_PERMISSIONS, scopes=("bot", "applications.commands")
        )
        embed = embeds.simple("💌 Invite me!", f"[Click here to add me to your server]({link})", embeds.OK)
        await ctx.send(embed=embed, ephemeral=True)


def run() -> None:
    settings = Settings.from_env()
    if not settings.token or settings.token == "your_discord_token":
        raise SystemExit(
            "No bot token found.\n"
            "Copy .env.example to .env and put your token after DISCORD_TOKEN=\n"
            "(Discord Developer Portal ▸ your app ▸ Bot ▸ Reset Token)."
        )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    bot = SeedBot(settings)
    try:
        bot.run(settings.token, log_level=logging.INFO, root_logger=True)
    except discord.LoginFailure:
        raise SystemExit("Discord rejected the token. Check DISCORD_TOKEN in your .env file.")
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Discord blocked the Message Content intent.\n"
            "Either turn on 'Message Content Intent' (Developer Portal ▸ Bot ▸ Privileged Gateway Intents)\n"
            "or set ENABLE_PREFIX_COMMANDS=false in .env to use slash commands only."
        )
