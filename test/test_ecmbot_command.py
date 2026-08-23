"""Tests for the nested command-set format in ECMBotCommandProcesser.

Commands are grouped as {"default": {...}, "<plugin_name>": {...}}; help()
groups output by set key and process_command() searches across all sets.
"""
import asyncio
import tempfile

import peewee

import core.ecmbot_command as ecm
from core.ecmbot_command import ECMBotCommandProcesser
from netease_plugin.ecmbot_netease_plugin import ECMBotNeteaseCommandPlugin


class FakePlayer:
    def __init__(self, loop=None, bot_config=None):
        self.is_joined = False
        self.volume = 0.5
        self.played = []       # [(path_or_url, source_type)] from play_track
        self.playlists = []    # dicts from play_playlist

    async def join_room(self, room_id):
        self.is_joined = True

    def leave_room(self):
        self.is_joined = False

    async def play_track(self, path_or_url, source_type):
        self.played.append((path_or_url, source_type))
        return True

    async def play_playlist(self, items, source_type,
                            shuffle=False, loop=False, item_resolver=None):
        self.playlists.append({
            "items": list(items),
            "source_type": source_type,
            "shuffle": shuffle,
            "loop": loop,
        })
        return True

    @property
    def is_playing_queue(self):
        return False

    def pause_track(self, flag):
        return None

    def stop(self):
        pass  # mirrors ECMBotPlayerV1: does not change is_joined

    def adjust_volume(self, volume):
        self.volume = volume


class MockConfig:
    def __init__(self):
        self.default_admin_user = []
        self.watch_room = None
        # Minimal plugins section so the Netease plugin can construct
        # (base_url/real_ip are required, no module defaults anymore).
        self.plugins = {
            "ECMBotNeteaseCommandPlugin": {
                "enable": True,
                "API_URL": "http://localhost:3000",
                "DEFAULT_REAL_IP": "36.110.15.25",
            }
        }


async def main():
    # Redirect DB + player so the test is fully offline.
    tmp_db = peewee.SqliteDatabase(tempfile.mktemp(suffix=".db"))
    ecm.ecm_db = tmp_db
    ecm.ECMBotUser._meta.database = tmp_db
    ecm.Music._meta.database = tmp_db
    ecm.BotRoom._meta.database = tmp_db
    ecm.ECMBotPlayerV1 = FakePlayer

    proc = ECMBotCommandProcesser(MockConfig(), plugins=[ECMBotNeteaseCommandPlugin])

    # --- structure: commands are grouped by set key -------------------------
    assert set(proc.commands.keys()) == {"default", "netease_plugin"}, proc.commands
    assert set(proc.admin_commands.keys()) == {"default", "netease_plugin"}, proc.admin_commands
    assert "ne_list" in proc.commands["netease_plugin"]
    assert "ne_list-music" in proc.commands["netease_plugin"]
    assert "ne_status" in proc.commands["netease_plugin"]
    assert "ne_login-qr" in proc.admin_commands["netease_plugin"]
    assert "help" in proc.commands["default"]
    print("structure OK:", {k: list(v) for k, v in proc.commands.items()})
    print("admin structure OK:", {k: list(v) for k, v in proc.admin_commands.items()})

    # --- help(): grouped by set key -----------------------------------------
    h = await proc.help("normal_user")
    assert "**▸ Default Commands**" in h, h
    assert "**▸ Netease Plugin Commands**" in h, h
    assert "`ne_list" in h, h
    assert "`ne_status" in h, h
    assert "**▸ Netease Plugin Admin Commands**" not in h, h  # non-admin
    print("--- help (normal user) ---")
    print(h)
    print()

    proc._ECMBotCommandProcesser__internal_add_admin("admin1", 2)
    h2 = await proc.help("admin1")
    assert "**▸ Default Admin Commands**" in h2, h2
    assert "**▸ Netease Plugin Admin Commands**" in h2, h2
    assert "`ne_login-qr" in h2, h2
    print("--- help (admin) ---")
    print(h2)
    print()

    # --- help <command>: prints the command's full docstring ------------------
    r = await proc.process_command("u1", "help ne_list")
    assert "List the current user's Netease playlists." in r, r
    assert "Usage: ne_list" in r, r
    assert "━━━ 📘 help: `ne_list` ━━━" in r, r
    print("--- help ne_list ---")
    print(r)
    print()

    r = await proc.process_command("u1", "help join-room")
    assert "Join room to play music" in r and "Usage: join-room [room-id]" in r, r
    print("--- help join-room ---")
    print(r)
    print()

    # unknown command -> message
    r = await proc.process_command("u1", "help not_a_command")
    assert "Unknown command: `not_a_command`" in r, r
    print("--- help <unknown> ---")
    print(r)
    print()

    # admin command hidden from non-admins in help detail too
    r = await proc.process_command("u1", "help ne_login-qr")
    assert "Unknown command" in r and "ne_login-qr" in r, r
    # but visible to admins
    r = await proc.process_command("admin1", "help ne_login-qr")
    assert "Start QR-code login" in r and "Usage: ne_login-qr" in r, r
    print("--- help ne_login-qr (admin) ---")
    print(r)
    print()

    # --- process_command(): routing across sets ------------------------------
    # Mock the plugin's netease client so no network is used.
    plugin = proc.plugin_instance["netease_plugin"]
    plugin.client.whoami = lambda: (12345, "tester")
    plugin.client.get_playlists = lambda uid, limit=100: [
        {"id": 111, "name": "My Favorites", "trackCount": 3},
    ]
    plugin.client.request = lambda path, params=None, timeout=60: {"code": 200, "message": "ok"}
    plugin.client.save_cookie = lambda c: None

    r = await proc.process_command("u1", "ne_list")
    assert "My Favorites" in r and "Usage" not in r, r
    print("--- ne_list routed to plugin set ---")
    print(r)
    print()

    # admin command: normal user denied -> help
    r = await proc.process_command("u1", "ne_login-mobile 13800000000")
    assert "Captcha" not in r and "ECMBot Commands" in r, r
    print("--- admin command denied for normal user (returns help) ---")
    print(r.splitlines()[0])
    print()

    # admin command: admin user allowed
    r = await proc.process_command("admin1", "ne_login-mobile 13800000000")
    assert "Captcha sent" in r, r
    print("--- admin command allowed for admin ---")
    print(r)
    print()

    # default-set command still works
    r = await proc.process_command("u1", "list-music 1")
    assert "No music tracks available" in r, r
    print("--- default-set command routed ---")
    print(r)
    print()

    # unknown command -> help
    r = await proc.process_command("u1", "not_a_command")
    assert "ECMBot Commands" in r, r
    print("--- unknown command returns help ---")
    print(r.splitlines()[0])
    print()

    # --- join_room: optional room_id, cached last room ----------------------
    # no cache yet -> usage + notice
    r = await proc.process_command("u1", "join-room")
    assert "Usage: join-room" in r and "No previously joined room" in r, r
    print("--- join-room without cache ---")
    print(r)
    print()

    # explicit room id -> joins and caches
    r = await proc.process_command("u1", "join-room !roomA:example.com")
    assert "Joining room !roomA:example.com." in r, r
    assert proc.ecmbot_player.is_joined is True
    assert proc._get_last_room() == "!roomA:example.com"
    print("--- join-room with explicit id ---")
    print(r)
    print()

    # no args -> reuses cached room, usage still shown
    r = await proc.process_command("u1", "join-room")
    assert "Usage: join-room" in r and "Joining room !roomA:example.com (last joined room)." in r, r
    assert proc._get_last_room() == "!roomA:example.com"
    print("--- join-room with cached room ---")
    print(r)
    print()

    # too many args -> usage
    r = await proc.process_command("u1", "join-room a b")
    assert "Usage: join-room <room-id>" == r, r
    print("--- join-room with too many args ---")
    print(r)
    print()

    # --- set-volume: last volume cached in BotRoom, restored on join ---------
    assert proc._get_last_volume() == 0.5, proc._get_last_volume()  # default
    r = await proc.process_command("u1", "set-volume 1.5")
    assert "Set volume to 1.5." in r, r
    assert proc.ecmbot_player.volume == 1.5
    assert proc._get_last_volume() == 1.5
    print("--- set-volume caches last volume ---")
    print(r)
    print()

    # leaving a room must not clear the cached volume
    await proc.process_command("u1", "leave-room")
    assert proc._get_last_volume() == 1.5

    # joining a (new) room restores the cached volume
    r = await proc.process_command("u1", "join-room !roomB:example.com")
    assert "Joining room !roomB:example.com." in r, r
    assert proc.ecmbot_player.volume == 1.5
    assert proc._get_last_room() == "!roomB:example.com"
    print("--- join-room restores cached volume ---")
    print(r)
    print()

    # invalid volume is rejected and cache is untouched
    r = await proc.process_command("u1", "set-volume 5")
    assert "between 0 and 2" in r, r
    assert proc._get_last_volume() == 1.5

    # --- play: validates the index and plays a library track ---------------
    await proc.process_command("u1", "join-room !roomC:example.com")
    r = await proc.process_command("u1", "play")
    assert r == "Usage: play <sound-index>", r
    r = await proc.process_command("u1", "play abc")
    assert "Sound index must be a positive number" in r, r
    r = await proc.process_command("u1", "play -1")
    assert "Sound index must be a positive number" in r, r

    # seed some library tracks
    for i in range(3):
        ecm.Music.get_or_create(sound_id=f"s{i}", defaults={
            "title": f"Track {i}", "file_path": f"/music/s{i}.wav"})
    r = await proc.process_command("u1", "play 1")
    assert "Playing sound Track" in r, r
    # order_by(sound_id): s0 -> s1 -> s2, so index 1 is s0.wav
    assert proc.ecmbot_player.played[-1][0] == "/music/s0.wav"
    assert proc.ecmbot_player.played[-1][1] == ecm.SourceType.FILE
    print("--- play: validation + single library track ---")
    print(r)
    print()

    # --- play_list_order: plays the whole library in order -----------------
    proc.ecmbot_player.playlists.clear()
    r = await proc.process_command("u1", "play-list-order")
    assert "Starting ordered playback of 3 tracks" in r, r
    pl = proc.ecmbot_player.playlists[-1]
    assert pl["shuffle"] is False and pl["loop"] is False
    assert pl["source_type"] == ecm.SourceType.FILE
    assert pl["items"] == ["/music/s0.wav", "/music/s1.wav", "/music/s2.wav"], pl
    print("--- play_list_order ---")
    print(r)
    print()

    # --- play_list_random: plays the whole library shuffled -----------------
    proc.ecmbot_player.playlists.clear()
    r = await proc.process_command("u1", "play-list-random")
    assert "Starting random playback of 3 tracks" in r, r
    pl = proc.ecmbot_player.playlists[-1]
    assert pl["shuffle"] is True and pl["loop"] is False
    assert pl["source_type"] == ecm.SourceType.FILE
    assert sorted(pl["items"]) == ["/music/s0.wav", "/music/s1.wav", "/music/s2.wav"]
    print("--- play_list_random ---")
    print(r)
    print()

    # --- empty library -> message -------------------------------------------
    r = await proc.process_command("u1", "play-list-order extra")
    assert r == "Usage: play-list-order", r
    print("--- play_list_order arg validation ---")
    print(r)
    print()

    # --- new commands are registered and listed in help ---------------------
    assert "play-list-order" in proc.commands["default"]
    assert "play-list-random" in proc.commands["default"]
    h = await proc.help("u1")
    assert "`play-list-order" in h and "`play-list-random" in h, h
    print("--- new commands registered + in help ---")
    print()

    # --- plugin state is cleared when a default play command takes over -----
    plugin = proc.plugin_instance["netease_plugin"]
    plugin._queue_playlist_ids = ["111"]
    plugin._queue_kind = "playlist"
    plugin._current_song = {"id": 999, "name": "stale"}
    await proc.process_command("u1", "play-list-order")
    assert plugin._queue_playlist_ids is None
    assert plugin._queue_kind is None
    assert plugin._current_song is None
    print("--- default play command clears netease plugin queue state ---")
    print()

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
