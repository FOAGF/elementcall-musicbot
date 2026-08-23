# ECMBot — Element Call Music Bot

A self-hosted Matrix bot that joins **Element Call** voice rooms and plays music in the voice channel. Control it entirely through chat commands — play local files, stream from URLs, or queue up your **Netease Cloud Music** playlists, all inside an end-to-end encrypted Matrix room.

ECMBot logs in as a Matrix user, joins a room, and publishes a LiveKit audio track that everyone in the Element Call can hear. Playback is streamed through `ffmpeg`, so MP3/WAV/FLAC and most audio sources work out of the box.

Before you step into the repo, I want to warn you a big part of the code is created by deepseek 🐋, please keep this in mind.

## Features

- 🎵 **Play anything** — local files, direct URLs or via plugin (Netease Cloud Music)
- 🔀 **Full queue control** — playlists with shuffle / loop modes
- 📺 **LiveKit powered** — a single stable audio track published for the whole session, so listener volume controls keep working across songs
- 🔐 **Matrix E2EE** — full encryption support via mautrix will let you add the bot to any channel, even the 
**encrypted ones**!
- 👮 **Role-based access** — normal commands for everyone, admin-level commands gated by permission level
- 💾 **SQLite storage** — music library, user roles, room/volume cache, and crypto state persisted locally

## Requirements

> **Platform:** Linux recommended (WSL works too). Other platforms are not supported at the moment.

- **Python 3.12** (recommended; newer versions may require extra work on pip package supports)
- **`ffmpeg`** — required for audio decoding/streaming (URL and non-WAV playback)
- **A Matrix homeserver account** for the bot (e.g. Synapse)
- **An Element Call-capable deployment** with a LiveKit server

## Installation

```bash
# 1. Install system dependencies (Debian/Ubuntu)
sudo apt update
sudo apt install -y ffmpeg

# 2. Create a virtual environment and install Python dependencies
python3.12 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

> You may ask, Is there a docker version?
> Not yet. There will be one this is planned to happen soon.

## Configuration

Copy the template and fill in your details:

```bash
cp config.json.template config.json
```

Basic configs
```json
{
  "server": {
    "livekit_url": "wss://your-livekit.example.com",
    "base_url": "https://matrix.example.com",
    "rtc_url": "https://your-element-call.example.com",
    "server_name": "example.com"
  },
  "bot": {
    "bot_id": "@musicbot:example.com",
    "pwd": "your-bot-password",
    "default_watch_room": ["!roomid:example.com"],
    "default_admin_user": ["@you:example.com"],
    "database": "ecm_database.db"
  }
}
```

- `server` — your Matrix homeserver, LiveKit / Element Call endpoints, and server name
- `bot.bot_id` / `bot.pwd` — the bot's Matrix account credentials
- `default_watch_room` — rooms the bot monitors for commands. These are **merged into the persistent watch list on every startup**, so they stay watched even after you add more rooms at runtime with `add-room`
- `default_admin_user` — users granted admin level 2; they are written to the user database at startup (applied on every run, not just the first)

Runtime state (device ID, access token, encryption keys, recovery key, **watch list**) is persisted automatically in the SQLite database, so the bot survives restarts without re-authentication.

> **Note:** the watch list is persistent and only grows at runtime. Removing a room from `default_watch_room` in `config.json` will **not** unwatch it — the runtime list in SQLite is authoritative once set.

## Usage

To Run in background

```bash
nohup python ecm_bot.py > ecmbot.log 2>&1 &
```

### Core commands
Mention the bot in a watched room, then send a command after the `:` (e.g. `@musicbot: help`).

You might found some of the commands here need admin power, make sure someone is set as the default admin.

| Command | Description |
| --- | --- |
| `help [cmd]` | List all commands, or detailed help for one |
| `join-room <room-id>` | Join a room's voice channel |
| `leave-room` | Leave the current voice channel |
| `play <index>` | Play a track from the local music library |
| `play-url <url>` | Stream audio from an http(s) URL |
| `pause` / `resume` | Pause / resume playback |
| `list-music [page]` | Browse the music library (paginated) |
| `set-volume <0.0–2.0>` | Adjust playback volume |
| `add-admin <user> <level>` | Grant admin rights (admin), currently only 2 levels |
| `add-room <room-id>` | Add a room to the persistent watch list (admin) |
| `load-music <dir>` | Import MP3/WAV files into the library (admin) |
| `clear-all-music` | Wipe the music library (admin) |

### Netease Cloud Music plugin

The bundled plugin turns the bot into a full Netease music player. It connects to a local NeteaseCloudMusicApi (**we will never not provide**), handles login (QR code or SMS).

| Command | Description |
| --- | --- |
| `ne_list` / `ne_list-music <id>` | List your playlists / their tracks |
| `ne_search <keyword>` | Search Netease music |
| `ne_play-single <id>` | Play one track |
| `ne_play-list-random/-loop <id...>` | Play playlists joined, shuffled or looping |
| `ne_play-album-random/-loop <id...>` | Same for albums |
| `ne_next` / `ne_play-next <id>` | Skip track / queue one after the current |
| `ne_clear` / `ne_status` | Stop playback / show queue status |
| `ne_login-qr` / `ne_login-mobile` / `ne_login-captcha` | Log in via QR code or SMS (admin) |
| `ne_logout` | Clear the saved session (admin) |

## PLEASE READ THIS LIMITATION SECTION
1. The bot can only be in **one element call room** at  the same time, there is no also no plan to improve this in the near future.

2. We will provide **no API support** for any of the plugins.

3. Currently the bot will not accept room invitations automatically, please make sure you add the bot to the rooms it needs before running this application.

4. The bot will always reset its credential if it didn't have one or the one it was using has been changed. Please keep that in mind.

## TODOs
+ [ ] Make the bot to accept element room invite either automatically or by admin

+ [ ] Create a docker for this whole project to support easier usage.

+ [ ] Create plugin to support other music source (if possible)

+ [ ] Create releases when upgrade

## Contribute to this project

Issues and pull requests are generally welcomed and encouraged. That said, please keep in mind that:

- Not every issue or PR will necessarily be fixed or merged — it depends on the problem, its scope, and whether it fits the project's direction.
- Before opening a PR, consider discussing the change in an issue first, especially for larger or architectural changes.
- Be respectful and constructive in discussions.

## Special Thanks
Thanks to the following who provided support while creating the original version

🐋 DeepSeek

@WhiT-Eboard

## Architecture

```
        Matrix room (E2EE)
        ┌─────────────────────────────┐
        │  @ecmbot  ◄── commands ──  │
        └──────────────┬──────────────┘
                       │
        ┌──────────────▼──────────────┐
        │      ECMBotClient          │   mautrix client: login, sync,
        │  (core/ecmbot_client.py)   │   encryption, message handling
        └──────────────┬──────────────┘
                       │
        ┌──────────────▼──────────────┐
        │  ECMBotCommandProcesser     │   command dispatch + admin gating
        │  (core/ecmbot_command.py)   │   ── plugins ──► Netease plugin
        └──────────────┬──────────────┘
                       │
        ┌──────────────▼──────────────┐
        │     ECMBotPlayerV1          │   queue / shuffle / loop sequencing
        │  (core/ecmbot_player_v1.py) │
        └──────────────┬──────────────┘
                       │
        ┌──────────────▼──────────────┐
        │      AudioPlayerV2          │   LiveKit audio source, gain control
        │   (core/audio_player_v2.py) │
        └──────────────┬──────────────┘
                       │  ffmpeg
        ┌──────────────▼──────────────┐
        │   ECRoom ──► LiveKit room   │   joins voice, publishes track
        └─────────────────────────────┘
```

## License

This project is licensed under the [MIT License](LICENSE) — copyright holder placeholder, fill it in before publishing.

### Dependency licenses

All runtime dependencies are permissive or weak-copyleft — **no GPL/AGPL code is used**, so MIT is fully compatible. Summary of the notable ones:

| Package | License | Notes |
| --- | --- | --- |
| `mautrix` (incl. `[encryption]`) | MPL-2.0 | File-level copyleft: fine as an unmodified dependency; any *modified* mautrix source files must stay MPL-2.0 |
| `python-olm` | Apache-2.0 | v3+ was relicensed from LGPL-3.0 — no copyleft obligation |
| `livekit` | Apache-2.0 | |
| `numpy` | BSD-3-Clause | bundles permissive sub-components (0BSD, MIT, Zlib, CC0-1.0) |
| `aiohttp` | Apache-2.0 | includes some MIT components |
| `peewee`, `pydub`, `attrs`, `urllib3`, `charset-normalizer`, `base58`, `aiosqlite` | MIT | |
| `requests`, `asyncpg`, `yarl`, `multidict`, `frozenlist`, `propcache`, `aiosignal`, `aiofiles`, `unpaddedbase64` | Apache-2.0 | |
| `idna`, `pycparser`, `protobuf` | BSD-3-Clause | |
| `pycryptodome` | BSD + Public Domain | |
| `certifi` | MPL-2.0 | |
| `cffi` | MIT-0 | |
| `typing-extensions`, `audioop-lts`, `aiohappyeyeballs` | PSF-2.0 | |


