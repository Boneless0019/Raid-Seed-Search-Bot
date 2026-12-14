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
| `DATA_DIR` | `data` | Folder with seed files, when you don't use a bucket. |
| `MAX_SEEDS_PER_COMBO` | `0` | Keep at most this many seeds per Pokémon + Tera type + shiny + star level in each file. `0` keeps them all. |
| `BUCKET`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `REGION`, `ENDPOINT` | *(empty)* | A storage bucket holding the seed pack (see [Big seed lists](#big-seed-lists-storage-bucket)). Any S3-compatible bucket works. |
| `SEED_BUCKET_PREFIX` | `seed-pack` | Folder inside the bucket. |
| `SEED_BUCKET_PATH_STYLE` | `false` | Set to `true` if your bucket needs path-style URLs. |
| `SEED_CACHE_MB` | `256` | Most disk space the bot uses for pieces it downloaded from the bucket. |
| `IMAGES_DIR` | `images` | Optional folder with your own Pokémon pictures. |
| `SPRITE_URL_TEMPLATE` | Pokémon HOME sprites from pokemondb.net | Picture used when there's no local image. Leave empty for no picture. |
| `GITHUB_URL` | this repo | Link shown in `/info`. |
| `DEV_GUILD_ID` | *(empty)* | A test server ID, so slash commands update there instantly. |
| `SYNC_COMMANDS` | `true` | Register slash commands with Discord when the bot starts. |

## Seed data

The seed lists aren't stored in this repo. They're in this Google Drive folder:
https://drive.google.com/drive/mobile/folders/1USRwX_Dwf6cB5_-CGw7C_JoLqdAC6nDw?usp=sharing

It holds four zips: **mints**, **bottle caps**, **herba seeds** and **shiny seeds** (the shiny one is about 1.7 GB, and 49 GB unzipped).

To load them, open the folder, copy each zip's link (right-click, Share, Copy link) and give the links to the import tool:

```bash
python tools/import_seeds.py "<mints link>" "<bottle caps link>" "<herba seeds link>" "<shiny seeds link>"
```

It fills your storage bucket (see [Big seed lists](#big-seed-lists-storage-bucket)), or a folder with `--out my-pack`. For just the small lists, you can also download those zips into the `data` folder.

## Adding seed data

The bot searches seed lists you provide; none are included in this repo. It reads the RaidCrawler-style export (one file per game, map and star level):

```json
{
  "meta": {"game": "Scarlet", "map_name": "Paldea", "stars": 5, "stage": 3},
  "seeds": [
    {"species": "Gholdengo", "shiny": "Yes", "tera_type": "Steel", "seed": "1A2B3C4D",
     "hp": 31, "atk": 0, "def": 31, "spa": 31, "spd": 31, "spe": 31,
     "nature": "Modest", "ability": "Good as Gold", "gender": "Genderless",
     "rewards": [{"count": 2, "item_id": 645, "name": "Ability Capsule"}]}
  ]
}
```

The bot never loads a whole file into memory. It reads each file once, front to back, and packs the seeds into small sorted pieces ("chunks", about 40,000 seeds each) with a small catalog that says which chunk holds which Pokémon, Tera type, shiny and reward. A search opens only the chunks it needs, so memory stays around 30 MB however many seeds you have.

### Small lists: a folder

For lists like mints, bottle caps or herba seeds, put the `.json` files, or the `.zip` files they came in, anywhere inside the `data` folder (sub-folders are fine). Game, map and stars come from each file's `meta`, and the folder or zip name becomes the category you can pick in `/search` (for example `mints` or `bottle caps`).

The bot builds its pack in `data/.pack` when it starts and checks for changed files every 10 minutes, so you can add lists without restarting.

### Big seed lists: storage bucket

Lists like a full shiny export (tens of GB unzipped) don't fit on a small host's disk. Keep them in a storage bucket instead, such as a [Railway Storage Bucket](https://docs.railway.com/storage-buckets), Cloudflare R2 or AWS S3:

1. Make a bucket and put its five settings (`BUCKET`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `REGION`, `ENDPOINT`) in `.env`. On Railway, reference the bucket's variables from the bot's service.
2. Fill the bucket with the import tool. Give it zips, `.json` files, folders, or share links/file ids of zips on Google Drive (shared as "Anyone with the link"):

   ```bash
   python tools/import_seeds.py "https://drive.google.com/file/d/<file id>/view" mints.zip "bottle caps.zip"
   ```

   It downloads and unzips as it goes, so it never stores the whole zip or the unzipped files. It needs about 100 MB of RAM and 100 MB of disk. Run it again any time: files that haven't changed are skipped, and only changed chunks are uploaded. If a download breaks halfway, the bucket keeps the previous copy of that file.
3. Start the bot with the same bucket settings. It downloads only the chunks a search needs and keeps at most `SEED_CACHE_MB` of them on disk.

On Railway, you can run the importer as a one-off from the bot's service (for example a second service with the start command `python tools/import_seeds.py` and the links in `SEED_SOURCES`), then remove it. About 15 million seeds pack to roughly 1.6 GB.

To test without a bucket, write the pack to a folder: `python tools/import_seeds.py --out my-pack mints.zip`.

### Older lists

Flat lists from earlier versions still work: a JSON list of raids in `data/Scarlet/paldea.json` and so on (the file path gives the game and map), or the old `Scarlet/` and `Violet/` folders next to `bot.py`.

Each older file is a list of raids:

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

This reads the `data` folder, lists every game and map, how many raids and shinies each has, checks every filter, and shows anything the bot can't read.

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
- `seedbot/data.py`: reading seed files (streamed, never loaded whole)
- `seedbot/sources.py`: folders, zips and Google Drive downloads, read front to back
- `seedbot/pack.py`: building the chunked seed pack and searching it, on disk or in a bucket
- `seedbot/raid.py`: building the raid request command
- `tools/check_data.py`: checking and converting seed files
- `tools/import_seeds.py`: filling a bucket (or folder) with the seed pack

## License

MIT. See [LICENSE](LICENSE).
