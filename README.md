# Rotom's Seed Search Bot

A Discord bot that finds **Tera Raid seeds** for **Pokémon Scarlet & Violet** across Paldea, Kitakami and Blueberry Academy, and gives you a ready-to-paste raid request command for your SysBot raid bot.

Everything happens in private menus with dropdowns and buttons, so nobody has to remember command arguments.

## Commands

| Slash command | Old-style command | What it does |
| --- | --- | --- |
| `/search` | `!search` | Pick a game and map, type a Pokémon, filter by Tera Type and shiny, then browse the matching raids. |
| `/rewards` | `!rewards` | Pick a reward and browse every raid that gives it. |
| `/randomshiny` | `!randomshiny` | Get a random shiny raid. Reroll as many times as you like. |
| `/info` | `!info` | What the bot does, how many raids are loaded, and a link to this repo. |
| `/invite` | `!invite` | A link to add the bot to another server. |
| `/help` | `!help` | The command list. |

- **Slash commands** open the menu right in the channel, visible only to you.
- **`!` commands** send the menu to your DMs (you need DMs from server members turned on).
- On every raid there's a **Raid command** button that gives you something like `$ra 1A2B3C4D 5 5` (seed, difficulty, story progress) to paste into your raid bot's channel.

## Setup

### 1. What you need

- **Python 3.9 or newer** ([python.org](https://www.python.org/downloads/))
- A **Discord bot** from the [Discord Developer Portal](https://discord.com/developers/applications)
- **Seed lists** for the maps you want (see [Adding seed data](#adding-seed-data))

### 2. Create the bot in Discord

1. In the Developer Portal, click **New Application** and give it a name.
2. Open the **Bot** tab and click **Reset Token**. Copy the token; you'll need it in step 4.
3. Still on the **Bot** tab, turn on **Message Content Intent** (only needed for the `!` commands; see the settings below to switch them off).

### 3. Download and install

```bash
git clone https://github.com/Boneless0019/Raid-Seed-Search-Bot.git
cd Raid-Seed-Search-Bot
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 4. Add your settings

Copy `.env.example` to a new file called `.env`, open it, and paste your token:

```env
DISCORD_TOKEN=paste_your_token_here
```

Never share `.env` or upload it to GitHub (it's already in `.gitignore`).

### 5. Start it

```bash
python bot.py
```

The console shows which seed lists it found. Then use `/invite` (or the Developer Portal's OAuth2 URL generator with the `bot` and `applications.commands` scopes) to add it to your server.

New slash commands can take up to an hour to show up everywhere. To see them instantly while testing, put your server's ID in `DEV_GUILD_ID` in `.env`.

## Settings (`.env`)

| Setting | Default | What it's for |
| --- | --- | --- |
| `DISCORD_TOKEN` | *(required)* | Your bot token. |
| `COMMAND_PREFIX` | `!` | Prefix for the old-style commands. |
| `ENABLE_PREFIX_COMMANDS` | `true` | Set to `false` for slash commands only (then the Message Content intent isn't needed). |
| `RAID_BOT_PREFIX` | `$` | Prefix of the raid bot that runs the `ra` command. |
| `DATA_DIR` | `data` | Folder with the seed lists. |
| `IMAGES_DIR` | `images` | Optional folder with your own Pokémon pictures. |
| `SPRITE_URL_TEMPLATE` | Pokémon HOME sprites from pokemondb.net | Picture used when there's no local image. Leave empty for no picture. |
| `GITHUB_URL` | this repo | Link shown in `/info`. |
| `DEV_GUILD_ID` | *(empty)* | A test server ID, so slash commands update there instantly. |
| `SYNC_COMMANDS` | `true` | Register slash commands with Discord when the bot starts. |

## Adding seed data

The bot searches seed lists you provide; none are included in this repo. Put one JSON file per game and map in the `data` folder:

```
data/
├── Scarlet/
│   ├── paldea.json
│   ├── kitakami.json
│   └── blueberry.json
└── Violet/
    ├── paldea.json
    ├── kitakami.json
    └── blueberry.json
```

You don't need all six. Maps without a file just say "no seed list yet". Files from the old layout (`Scarlet/` and `Violet/` folders next to `bot.py`) still work. The bot re-reads a file when it changes, so you can update lists without restarting.

Each file is a list of raids:

```json
[
  {
    "Pokemon": "Pikachu",
    "Seed": "1A2B3C4D",
    "Difficulty": "5 Stars",
    "Tera": "Electric",
    "IsShiny": "Yes",
    "Rewards": "Ability Patch",
    "HP": 31, "Atk": 31, "Def": 31, "SpA": 31, "SpD": 31, "Spe": 31,
    "Ability": "Static",
    "Nature": "Jolly",
    "Gender": "Male",
    "Height": "0.4 m",
    "Weight": "6.0 kg",
    "Scale": "128",
    "StoryProgress": 5
  }
]
```

- **Required:** `Pokemon` and `Seed`.
- **Needed for the raid command:** `Difficulty` with a number from 1 to 7 (`5`, `5 Stars` and `5★` all work).
- **Optional:** everything else. `IsShiny` accepts `Yes`/`No` or `true`/`false`. `StoryProgress` (3 to 6) is used for the raid command when it fits the difficulty; otherwise the bot picks one the raid bot will accept.

### From a spreadsheet

If your seeds are in Excel or Google Sheets, save them as CSV with a header row and convert:

```bash
python tools/check_data.py convert my_seeds.csv data/Scarlet/paldea.json
```

Column names are matched loosely (`Species` works for `Pokemon`, `Shiny` for `IsShiny`, `Stars` for `Difficulty`).

### Check your files

```bash
python tools/check_data.py
```

This lists every game and map, how many raids and shinies each file has, and anything the bot can't read.

## Optional extras

- **Your own pictures:** put PNGs in `images/shiny/` and `images/regular/`, named like `pikachu.png` or `iron_valiant.png` (lowercase, spaces become `_`). They're used instead of the online sprites.
- **Tera Type emojis:** copy `tera_emojis.example.json` to `tera_emojis.json` and fill in your server's emoji codes (type `\:emojiname:` in Discord to get one).

## For developers

```bash
pip install -r requirements-dev.txt
pytest
```

Code layout:

- `bot.py`: starts the bot
- `seedbot/bot.py`: commands, startup and error handling
- `seedbot/views.py`: the menus (dropdowns, buttons, pop-up forms)
- `seedbot/embeds.py`: how results look
- `seedbot/data.py`: reading and searching seed files
- `seedbot/raid.py`: building the raid request command
- `tools/check_data.py`: checking and converting seed files

## License

MIT. See [LICENSE](LICENSE).
