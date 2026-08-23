import json
import datetime
import os
from peewee import (
    Model, 
    SqliteDatabase, 
    CharField,
    IntegerField,
    DateField,
    FloatField,
    SQL
)
from core.ecmbot_config import ECMDB_PATH, ECMBotConfig
import asyncio
from core.ecmbot_player import ECMBotPlayerV1, SourceType


ecm_db = SqliteDatabase(ECMDB_PATH)

class BaseModel(Model):
    class Meta:
        database = ecm_db

class ECMBotUser(BaseModel):
    user_id = CharField(primary_key=True)
    admin_level = IntegerField(default=0)
    created_at = DateField()

class Music(BaseModel):
    sound_id = CharField(primary_key=True)
    title = CharField()
    file_path = CharField()

class BotRoom(BaseModel):
    """Cache of the last room the bot joined and the last volume (single row, id=1)."""
    id = IntegerField(primary_key=True)
    room_id = CharField()
    joined_at = DateField()
    volume = FloatField(default=0.5)

TEST_MUSIC="test.wav"
PAGE_SIZE = 10

from netease_plugin.ecmbot_netease_plugin import ECMBotNeteaseCommandPlugin
AVAILABLE_PLUGINS = [ECMBotNeteaseCommandPlugin]

class ECMBotCommandProcesser:
    def __init__(self, config: ECMBotConfig):
        self.config = config
        loop = asyncio.get_event_loop()
        self.ecmbot_player = ECMBotPlayerV1(loop=loop, bot_config=self.config)

        self.default_commands = {
            "help": self.help,
            "join-room": self.join_room,
            "leave-room": self.leave_room,
            "play": self.play,
            "play-url": self.play_url,
            "play-list-order": self.play_list_order,
            "play-list-random": self.play_list_random,
            "next": self.next_track,
            "pause": self.pause,
            "resume": self.resume,
            "list-music": self.list_music,
            "set-volume": self.set_volume,
            "status": self.status,
        }
        self.default_admin_commands = {
            "add-admin": self.add_admin,
            "add-room": self.add_room,
            "load-music": self.load_music,
            "verify-status": self.verify_status,
            "clear-all-music": self.clear_music_list,
        }
        # Commands are grouped by set: {"default": {...}, "<plugin_name>": {...}}
        self.commands = {"default": self.default_commands.copy()}
        self.admin_commands = {"default": self.default_admin_commands.copy()}

        self.plugin_instance = {}
        self._register_plugin()


        self.db = ecm_db
        self.db.connect(True)
        self.db.create_tables([ECMBotUser])
        self.db.create_tables([Music])
        self.db.create_tables([BotRoom])
        self.current_room: str = None
        self.player = None
        self.bot_client = None
        self.play_list = {}
        # Currently playing track for single plays (play / play-url). Queue
        # playback (play-list-*) resolves its current track from the player's
        # queue state instead. Cleared when a queue takes over.
        self._current_track = None

        for admin_user in self.config.default_admin_user:
            self.__internal_add_admin(admin_user, 2)

    def _register_plugin(self):
        """Instantiate and register plugins, applying per-plugin config settings.

        ``self.plugins`` (constructor arg) is the list of plugin classes the
        bot wants to load; it is supplied explicitly by the composition root
        (``ecmbot_client.ECMBotClient``) — there is no implicit default set.
        config.json's ``plugins`` section then decides per class whether it is
        enabled (``enable``, default True) and which settings it gets: the
        Netease plugin accepts ``API_URL`` (-> ``base_url``) and
        ``DEFAULT_REAL_IP`` (-> ``real_ip``), which flow through to
        ``netease_client.NeteaseClient``. Plugins must supply their required
        settings or their constructor raises.
        """
        plugins_config = getattr(self.config, "plugins", None) or {}
        for plugin_class in AVAILABLE_PLUGINS:
            # Per-plugin settings are keyed by the plugin class name, e.g.
            # "ECMBotNeteaseCommandPlugin": {"enable": true, ...}.
            cfg = (plugins_config.get(plugin_class.__name__)
                   or {})
            if cfg.get("enable", False) is False:
                continue  # explicitly disabled in config

            # Map generic config keys to the plugin constructor kwargs.
            plugin_conf = {}
            if "API_URL" in cfg:
                plugin_conf["base_url"] = cfg["API_URL"]
            if "DEFAULT_REAL_IP" in cfg:
                plugin_conf["real_ip"] = cfg["DEFAULT_REAL_IP"]

            self.plugin_instance[plugin_class.NAME] = plugin_class(self.ecmbot_player, plugin_conf)
            self._register_plugin_commands(plugin_class.NAME, *self.plugin_instance[plugin_class.NAME].get_commands())

    def _register_plugin_commands(self, plugin_name, command, admin_command):
        self.commands[plugin_name] = command
        self.admin_commands[plugin_name] = admin_command


    def set_bot_client(self, bot_client):
        """Set the bot client reference for status commands."""
        self.bot_client = bot_client

    def _check_admin_privilege(self, user_id: str) -> int:
        """Check if the user has admin privileges."""
        user = ECMBotUser.get_or_none(ECMBotUser.user_id == user_id)
        if not user:
            return 0
        return user.admin_level
    
    def __internal_add_admin(self, user_id: str, admin_level: int):
        user = ECMBotUser.get_or_none(ECMBotUser.user_id == user_id)
        if not user:
            user = ECMBotUser.create(user_id=user_id, admin_level=admin_level, created_at=datetime.date.today())
            print(f"New User {user_id} created with admin level {admin_level}")

        user.admin_level = admin_level
        user.save()

    async def add_admin(self, user_id: str, *args):
        """Add a user as an admin.
             Usage: add-admin <user-id> <admin-level>
        """

        if len(args) != 2:
            return "Usage: add-admin <user-id> <admin-level>"

        user_id, admin_level = args
        if not admin_level.isdigit():
            return "Admin level must be a number."
        self.__internal_add_admin(user_id, int(admin_level))
        
        return f"Updated {user_id} to admin level {admin_level}."
    
    async def add_room(self, user_id: str, *args):
        """Add a room to the watch list.
             Usage: add-room <room-id>
        """

        if len(args) != 1:
            return "Usage: add-room <room-id>"

        room_id = args[0]
        if self.config.watch_room:
            room_config = json.loads(self.config.watch_room)
        else:
            # First room: seed the watch list from the static defaults so
            # add-room doesn't silently drop default_watch_room entries.
            room_config = list(getattr(self.config, "default_watch_room", None) or [])
        if room_id in room_config:
            return f"Room {room_id} is already in the watch list."
        room_config.append(room_id)
        # Persist first, then rebuild the filter so the new room takes effect.
        self.config.watch_room = json.dumps(room_config)
        # TODO: UPDATE FILTER
        await self.bot_client.restart_sync()
        return f"Added room {room_id} to watch list."

    def _get_last_room(self):
        """Return the last joined room id, or None if never joined."""
        row = BotRoom.get_or_none(BotRoom.id == 1)
        return row.room_id if row else None

    def _set_last_room(self, room_id: str):
        """Persist the most recently joined room (single-row cache)."""
        row, _ = BotRoom.get_or_create(
            id=1, defaults={"room_id": room_id, "joined_at": datetime.date.today()})
        row.room_id = room_id
        row.joined_at = datetime.date.today()
        row.save()

    def _get_last_volume(self):
        """Return the cached last volume, or None if never set."""
        row = BotRoom.get_or_none(BotRoom.id == 1)
        return row.volume if row else None

    def _set_last_volume(self, volume: float):
        """Persist the most recently used volume (single-row cache)."""
        row, _ = BotRoom.get_or_create(
            id=1,
            defaults={"room_id": "", "joined_at": datetime.date.today(),
                      "volume": volume})
        row.volume = volume
        row.save()

    async def join_room(self, user_id: str, *args):
        """Join room to play music in the voice channel.
             Usage: join-room [room-id]
        """
        if len(args) > 1:
            return "Usage: join-room <room-id>"

        if args:
            room_id = args[0]
        else:
            room_id = self._get_last_room()
            if not room_id:
                return ("Usage: join-room <room-id>\n"
                        "No previously joined room found.")

        if self.ecmbot_player.is_joined:
            self.ecmbot_player.leave_room()
        try:
            await self.ecmbot_player.join_room(room_id)
            self.play_list[room_id] = []
        except Exception as e:
            return f"Failed to join room {room_id}: {e}"

        self._set_last_room(room_id)
        # Restore the last volume from the cache (applies to any room).
        cached_volume = self._get_last_volume()
        if cached_volume is not None:
            self.ecmbot_player.adjust_volume(cached_volume)
        if not args:
            return (f"Usage: join-room <room-id>\n"
                    f"Joining room {room_id} (last joined room).")
        return f"Joining room {room_id}."
    
    async def leave_room(self, user_id: str, *args):
        """Leave the current room.
             Usage: leave-room
        """
        if len(args) != 0:
            return "Usage: leave-room"
        if not self.ecmbot_player:
            return "Bot is not in any room."
        try:
            self.ecmbot_player.leave_room()
        except Exception as e:
            return f"Failed to leave room: {e}"
        self._current_track = None
        return "Left the room."

    def _stop_any_queue(self):
        """Stop any running playlist queue and clear plugin playback state.

        The player and each plugin keep their own queue state. If a plugin is
        playing a playlist and a default-set play command fires, only stopping
        the player would leave the plugin's local queue/current-track metadata
        stale (its status/next-track commands would desync). This stops the
        player's background sequencer AND resets every plugin's local queue
        state (via an optional ``_stop_queue`` hook), so the new play takes
        over cleanly.
        """
        if self.ecmbot_player:
            self.ecmbot_player.stop()
        for plugin in self.plugin_instance.values():
            stop = getattr(plugin, "_stop_queue", None)
            if callable(stop):
                stop()

    async def play(self, user_id: str, *args):
        """Play music in the current room.
             Usage: play <sound-index>
        """
        if len(args) != 1:
            return "Usage: play <sound-index>"
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use join-room <room-id> to join a room first."
        sound_index = args[0]
        if not sound_index.isdigit():
            return "Sound index must be a positive number."
        sound_index = int(sound_index)

        tracks = list(Music.select().order_by(Music.sound_id))
        if not tracks:
            return "No music tracks available. Use load-music <directory> to add tracks first."
        if sound_index < 1 or sound_index > len(tracks):
            return "Music not found."

        # Always build a queue — even for a single play — so `next` can
        # advance through the rest of the library. Starts at the requested
        # track and plays to the end (in sound_id order).
        queue = tracks[sound_index - 1:]

        # Stop any running playlist (from this or a plugin) so the new queue
        # takes over cleanly (otherwise the old queue would resume).
        self._stop_any_queue()
        self._current_track = None  # the queue now drives the current track
        try:
            await self.ecmbot_player.play_playlist(
                [t.file_path for t in queue],
                source_type=SourceType.FILE,
                shuffle=False,
                loop=False,
            )
        except Exception as exc:
            return f"Failed to play: {exc}"
        return (f"▶ Playing sound {queue[0].title} in room "
                f"({len(queue)} track(s) queued).")
    
    async def play_url(self, user_id: str, *args):
        """Play music from a URL in the current room.
             Usage: play-url <url>
        """
        if len(args) != 1:
            return "Usage: play-url <url>"
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use join-room <room-id> to join a room first." 
        url = args[0]
        if not (url.startswith("http://") or url.startswith("https://")):
            return "Invalid URL. URL must start with http:// or https://"

        # Stop any running playlist (from this or a plugin) so this single
        # track takes over cleanly (otherwise the old queue would resume).
        self._stop_any_queue()
        await self.ecmbot_player.play_track(url, source_type=SourceType.URL)
        self._current_track = url
        return f"Playing sound from URL in room."

    async def _play_music_library(self, shuffle: bool) -> str:
        """Start playing the full local music library (order or shuffled).

        Gathers every track in ``Music`` (sorted by ``sound_id``) and feeds them
        to ECMBotPlayerV1.play_playlist() with ``SourceType.FILE``. The player's
        background sequencer drives track-to-track transitions and stops at the
        end of the list.
        """
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use join-room <room-id> to join a room first."
        tracks = list(Music.select().order_by(Music.sound_id))
        if not tracks:
            return "No music tracks available. Use load-music <directory> to add tracks first."

        # Take over from any running playlist (stops the player's queue and
        # clears each plugin's state via _stop_queue) so nothing desyncs.
        self._stop_any_queue()
        self._current_track = None  # the queue now drives the current track
        try:
            await self.ecmbot_player.play_playlist(
                [t.file_path for t in tracks],
                source_type=SourceType.FILE,
                shuffle=shuffle,
                loop=False,
            )
        except Exception as exc:
            return f"Failed to start playlist: {exc}"
        mode = "random" if shuffle else "ordered"
        return (f"\u25b6 Starting {mode} playback of {len(tracks)} tracks "
                f"from the music library. `pause`/`resume` to control.")

    async def play_list_order(self, user_id: str, *args):
        """Play the full music library in order.
             Usage: play-list-order
        """
        if len(args) != 0:
            return "Usage: play-list-order"
        return await self._play_music_library(shuffle=False)

    async def play_list_random(self, user_id: str, *args):
        """Play the full music library in random order.
             Usage: play-list-random
        """
        if len(args) != 0:
            return "Usage: play-list-random"
        return await self._play_music_library(shuffle=True)

    async def next_track(self, user_id: str, *args):
        """Skip to the next track in the current queue.
             Usage: next
        """
        if len(args) != 0:
            return "Usage: next"
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use join-room <room-id> to join a room first."
        if not self.ecmbot_player.is_playing_queue:
            return "No playlist is playing."
        has_next = self.ecmbot_player.next_track()
        if has_next:
            return "⏭ Skipped to the next track."
        return "⏹ Skipped; no more tracks — stopped playing."

    async def pause(self, user_id: str, *args):
        """Pause or resume the current track.
             Usage: pause
        """
        self.ecmbot_player.pause_track(True)
        return "Paused playing."

    async def resume(self, user_id: str, *args):
        """Resume the current track.
             Usage: resume
        """
        self.ecmbot_player.pause_track(False)
        return "Resumed playing."
    
    async def list_music(self, user_id: str, *args):
        """List all available music tracks.
             Usage: list-music [page-number]
        """
        if len(args) != 1 or not args[0].isdigit():
            return "Usage: list-music [page-number]"
        
        total_tracks = Music.select().count()
        page_number = int(args[0])
        if total_tracks == 0:
            return "No music tracks available."
        total_pages = total_tracks // PAGE_SIZE + (1 if total_tracks % PAGE_SIZE > 0 else 0)
        music_list = Music.select().order_by(Music.title).paginate(page_number, PAGE_SIZE)
        if page_number > total_pages or page_number < 1:
            return f"No music tracks found on page {page_number}, max page is {total_pages}."

        def generate_music_list_reply(music_list, page_number, total_pages):
            lines = [
                "━━━ 🎶 **Music Library** ━━━",
                "",
            ]

            if total_pages > 1:
                lines.append(f"_Page {page_number} of {total_pages}  ·  {len(music_list)} tracks shown_")
            else:
                lines.append(f"_Total: {len(music_list)} track(s)_")
            lines.append("")

            for idx, music in enumerate(music_list):
                num = idx + 1 + (page_number - 1) * PAGE_SIZE
                emoji = "🎵"
                lines.append(f"  **{num:02d}.**  {emoji}  `{music.title}`")

            return "\n".join(lines)
        reply = generate_music_list_reply(music_list, page_number, total_pages)
        return reply

    async def status(self, user_id: str, *args):
        """Show the currently playing track and the music queue.
             Usage: status
        """
        if len(args) != 0:
            return "Usage: status"

        player = self.ecmbot_player
        lines = ["━━━ 🎶 **Playback Status** ━━━", ""]

        # Resolve file paths to titles in one query, so large libraries
        # don't cause a DB lookup per track.
        title_by_path = {
            m.file_path: m.title
            for m in Music.select(Music.file_path, Music.title)
        }

        def display_label(item):
            """Human-readable label for a queue item (file path or url)."""
            title = title_by_path.get(item)
            if title:
                return title
            return item if len(item) <= 72 else item[:69] + "..."

        def audio_task_running():
            """True while the underlying audio player still has a live task."""
            audio = getattr(player, "_player", None)
            task = getattr(audio, "_task", None)
            return bool(task and not task.done())

        # Current track: from the player's queue when a playlist is running,
        # otherwise from a single-track play (only if audio is still live, so
        # a finished or stopped track doesn't show a stale entry).
        current = None
        order = None
        idx = None
        if player and player.is_playing_queue and player.queue_items:
            order = list(player.queue_order or [])
            idx = player.queue_index or 0
            if 0 <= idx < len(order) and 0 <= order[idx] < len(player.queue_items):
                current = player.queue_items[order[idx]]
        elif self._current_track and audio_task_running():
            current = self._current_track

        if current:
            now_playing = f"**Now Playing:** {display_label(current)}"
            if player and player.is_paused:
                now_playing += "  ⏸ _(paused)_"
            lines.append(now_playing)
        else:
            lines.append("**Now Playing:** _nothing_")

        lines.append("")
        if order is not None and idx is not None:
            source_types = getattr(player, "_queue_source_types", []) or []
            label = "Music Library" if source_types and source_types[0] == SourceType.FILE else "Playlist"
            modes = []
            if getattr(player, "_queue_shuffle", False):
                modes.append("random")
            if getattr(player, "_queue_loop", False):
                modes.append("loop")
            if not modes:
                modes.append("ordered")
            lines.append(f"**Queue:** {label} · {' · '.join(modes)} · "
                         f"{len(player.queue_items)} tracks")
            lines.append("")
            start = max(0, idx - 5)
            end = min(len(order), idx + 6)
            if start > 0:
                lines.append(f"  _... {start} tracks above_")
            for pos in range(start, end):
                item = player.queue_items[order[pos]]
                marker = "▶ " if pos == idx else "   "
                lines.append(f"{marker}{pos + 1:3d}. {display_label(item)}")
            if end < len(order):
                lines.append(f"  _... {len(order) - end} tracks below_")
        else:
            lines.append("**Queue:** _no playlist playing_")

        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    async def set_volume(self, user_id: str, *args):
        """Set the volume for the current track.
             Usage: set-volume <volume-level>(1.0 is 100%)
        """
        if len(args) != 1:
            return "Usage: set-volume <volume-level>(1.0 is 100%)"
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use join-room <room-id> to join a room first." 
        volume_level = args[0]
        try:
            volume = float(volume_level)
            if volume < 0 or volume > 2:
                return "Volume level must be between 0 and 2."
        except ValueError:
            return "Invalid volume level. Volume level must be a number between 0 and 2."
        
        self.ecmbot_player.adjust_volume(volume)
        self._set_last_volume(volume)
        return f"Set volume to {volume}."

    async def load_music(self, user_id: str, *args):
        """Load music files from a directory.
             Usage: load-music <directory>
        """
        if len(args) != 1:
            return "Usage: load-music <directory>"

        directory = args[0]
        # Implement logic to load music files from the directory and update the database
        # For simplicity, let's assume we load all .wav files in the directory
        if not os.path.isdir(directory):
            return f"Directory '{directory}' does not exist."
        for filename in os.listdir(directory):
            if filename.endswith(".wav") or filename.endswith(".mp3"):
                sound_id = os.path.splitext(filename)[0]
                file_path = os.path.abspath(os.path.join(directory, filename))
                music, created = Music.get_or_create(sound_id=sound_id, defaults={'title': filename, 'file_path': file_path})
                if music:
                    music.title = filename
                    music.file_path = file_path
                    music.save()

        return f"Loaded music track from directory '{directory}'."
    
    async def clear_music_list(self, user_id: str, *args):
        """Clear all music tracks from the database.
             Usage: clear-all-music
        """
        if len(args) != 0:
            return "Usage: clear-all-music"

        deleted_count = Music.delete().execute()
        return f"Cleared music list, deleted {deleted_count} tracks."

    @staticmethod
    def _format_command_set(set_name: str, cmd_set: dict, admin: bool = False) -> list:
        """Format one command set as a help section, titled by its dict key."""
        title = set_name.replace("_", " ").title()
        label = "Admin Commands" if admin else "Commands"
        lines = [f"**▸ {title} {label}**"]
        for name, func in cmd_set.items():
            doc = func.__doc__.strip().split('\n')[0] if func.__doc__ else ""
            lines.append(f"  `{name:12}`  {doc}")
        return lines

    async def help(self, user_id: str, *args):
        """Show available commands and usage, grouped by command set.
             Usage: help [command]
        """
        if len(args) == 1:
            return await self._command_help(user_id, args[0])

        lines = [
            "━━━ 🎵 **ECMBot Commands** ━━━",
            "",
        ]

        for set_name, cmd_set in self.commands.items():
            lines.extend(self._format_command_set(set_name, cmd_set))
            lines.append("")

        if self._check_admin_privilege(user_id) > 0:
            for set_name, cmd_set in self.admin_commands.items():
                lines.extend(self._format_command_set(set_name, cmd_set, admin=True))
                lines.append("")

        lines.extend([
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "_Tip: Use_ `help <command>` _for detailed usage._",
        ])

        return "\n".join(lines)

    async def _command_help(self, user_id: str, cmd: str) -> str:
        """Return the full help message for a single command."""
        for cmd_set in self.commands.values():
            if cmd in cmd_set:
                return self._format_help_detail(cmd, cmd_set[cmd])
        for cmd_set in self.admin_commands.values():
            if cmd in cmd_set:
                if self._check_admin_privilege(user_id) < 2:
                    break  # admin commands stay hidden from non-admins
                return self._format_help_detail(cmd, cmd_set[cmd])
        return f"Unknown command: `{cmd}`. Use `help` for the command list."

    @staticmethod
    def _format_help_detail(name: str, func) -> str:
        """Format the full docstring of a command as its help message."""
        doc = func.__doc__ or ""
        doc_lines = [line.strip() for line in doc.strip().split("\n") if line.strip()]
        return "\n".join([f"━━━ 📘 help: `{name}` ━━━", "", *doc_lines])

    async def verify_status(self, user_id: str, *args) -> str:
        """Show device verification and cross-signing status.
             Usage: verify-status
        """
        if not self.bot_client or not self.bot_client.client or not self.bot_client.client.crypto:
            return "Bot not fully initialized yet."

        crypto = self.bot_client.client.crypto
        account = crypto.account

        lines = [
            "**Device Verification Status**",
            f"Device ID: {self.bot_client.device_id}",
            f"Account shared: {account.shared}",
            f"Identity key: {account.identity_key}",
        ]

        # Check cross-signing keys
        if hasattr(crypto, '_cross_signing_public_keys') and crypto._cross_signing_public_keys:
            lines.append("Cross-signing: ✓ (keys present)")
        else:
            lines.append("Cross-signing: ✗ (not set up)")

        # Check recovery key
        if self.bot_client.config.recovery_key:
            lines.append("Recovery key: ✓ (stored)")
        else:
            lines.append("Recovery key: ✗ (not generated)")

        return "\n".join(lines)

    async def process_command(self, user_id: str, command: str) -> str:
        parts = command.strip().split()
        if not parts:
            return await self.help(user_id)

        cmd, *args = parts
        for cmd_set in self.commands.values():
            if cmd in cmd_set:
                return await cmd_set[cmd](user_id, *args)
        for cmd_set in self.admin_commands.values():
            if cmd in cmd_set:
                if self._check_admin_privilege(user_id) < 2:
                    return await self.help(user_id)
                return await cmd_set[cmd](user_id, *args)
        return await self.help(user_id)


if __name__ == "__main__":
    processor = ECMBotCommandProcesser(None)
    print(processor.play("user1", "1"))

