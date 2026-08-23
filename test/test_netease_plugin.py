"""Smoke test for ECMBotNeteaseCommandPlugin (no network needed).

The plugin is designed to be merged into ECMBotCommandProcesser via its
`command` / `admin_command` dicts; dispatch and admin gating are the
processor's job. This test therefore calls the plugin functions directly.
"""
import asyncio
import types

from netease_plugin.ecmbot_netease_plugin import ECMBotNeteaseCommandPlugin


class FakePlayer:
    def __init__(self):
        self.is_joined = True
        self.played = []
        self.paused = False
        self.is_playing_queue = False
        self.queue_items = []
        self.queue_order = []
        self.queue_index = 0

    async def play_track(self, path_or_url, source_type):
        self.played.append(path_or_url)

    async def play_playlist(self, items, source_type=None, shuffle=False, loop=False):
        self.played.extend(items)
        self.queue_items = list(items)
        self.queue_order = list(range(len(items)))
        self.queue_index = 0
        self.is_playing_queue = True

    def next_track(self):
        return self.is_playing_queue

    async def play_single_next(self, item, source_type=None):
        self.played.append(item)
        self.is_playing_queue = True
        return True

    def stop(self):
        self.is_playing_queue = False
        self.queue_items = []
        self.queue_order = []
        self.queue_index = 0
        self.paused = False

    def pause_track(self, flag):
        self.paused = True


def make_plugin():
    player = FakePlayer()
    # base_url/real_ip are required (no module defaults anymore); normally
    # they come from config.json's plugins section. The client is replaced
    # with a fake below, so these only need to pass construction.
    plugin = ECMBotNeteaseCommandPlugin(
        player, base_url="http://localhost:3000", real_ip="36.110.15.25")

    # Mock the Netease client so no network is used.
    fake = types.SimpleNamespace()
    plugin.client = fake

    fake.whoami = lambda: (12345, "tester")
    fake.get_playlists = lambda uid, limit=100: [
        {"id": 111, "name": "My Favorites", "trackCount": 3},
        {"id": 222, "name": "Chill", "trackCount": 5},
    ]
    fake.get_playlist_songs = lambda pid, limit=1000: [
        {"id": 1, "name": "Song A", "ar": [{"name": "Artist A"}], "al": {"name": "Alb A"}, "dt": 120000},
        {"id": 2, "name": "Song B", "ar": [{"name": "Artist B"}], "al": {"name": "Alb B"}, "dt": 90000},
        {"id": 3, "name": "Song C", "ar": [{"name": "Artist C"}], "al": {"name": "Alb C"}, "dt": 60000},
    ]
    fake.search_songs = lambda kw, limit=30: [
        {"id": 9, "name": "Result 1", "ar": [{"name": "R A"}], "al": {"name": "R Alb"}, "dt": 100000},
    ]
    fake.get_song_url = lambda sid, br=320000: f"http://example.com/{sid}.mp3"
    fake.get_song_detail = lambda sid: {
        "id": int(sid), "name": f"Song {sid}",
        "ar": [{"name": f"Artist {sid}"}],
        "al": {"name": "Alb"}, "dt": 120000,
    }
    fake.request = lambda path, params=None, timeout=60: {
        "code": 200, "message": "ok",
    }
    fake.login_qr = lambda: None
    fake.save_cookie = lambda c: None
    fake.clear_cookie = lambda: None
    fake.login_status = lambda: {
        "code": 200,
        "account": {"id": 12345, "userName": "tester", "vipType": 11},
        "profile": {
            "nickname": "tester", "userId": 12345,
            "avatarUrl": "https://p1.music.126.net/avatar.jpg",
            "signature": "hello", "vipType": 11,
        },
    }
    return plugin, player


async def run(name, coro):
    result = await coro
    print(f"--- {name} ---")
    print(result)
    print()
    return result


async def main():
    plugin, player = make_plugin()

    # Command dicts are the plugin interface (merged by the processor).
    assert set(plugin.command) == {
        "ne_list", "ne_list-music", "ne_search", "ne_play-single",
        "ne_play-list-random", "ne_play-list-loop", "ne_next", "ne_play-next",
        "ne_stop", "ne_status", "ne_account-info",
    }, plugin.command.keys()
    assert set(plugin.admin_command) == {
        "ne_login-qr", "ne_login-mobile", "ne_login-captcha", "ne_logout",
    }, plugin.admin_command.keys()

    await run("ne_list", plugin.usr_list("u1"))
    await run("ne_list bad args", plugin.usr_list("u1", "extra"))
    await run("ne_list_music", plugin.music_lists("u1", "222"))
    await run("ne_search", plugin.music_search("u1", "海阔天空"))

    await run("ne_status (idle)", plugin.status("u1"))
    assert "Now Playing:** _nothing_" in await plugin.status("u1")

    await run("ne_play_single", plugin.play_single("u1", "42"))
    assert player.played == ["http://example.com/42.mp3"], player.played

    await run("ne_status (after single)", plugin.status("u1"))
    st = await plugin.status("u1")
    assert "Song 42 - Artist 42" in st and "_nothing_" not in st, st
    assert "**Queue:** _no playlist playing_" in st, st

    # playlist random: mock _fetch_urls to avoid calling fake.request with ids
    plugin._fetch_urls = lambda ids, br=320000: {str(i): f"http://example.com/{i}.mp3" for i in ids}
    await run("ne_play_list_random", plugin.play_list_random("u1", "222"))
    assert player.is_playing_queue is True
    assert len(player.queue_order) == 3

    await run("ne_status (queue playing)", plugin.status("u1"))
    st = await plugin.status("u1")
    assert "**Queue:** playlist `222`" in st, st
    assert "▶" in st and "Song A" in st, st
    await run("ne_stop", plugin.stop_playback("u1"))
    assert player.is_playing_queue is False

    st = await plugin.status("u1")
    assert "Now Playing:** _nothing_" in st, st
    assert "**Queue:** _no playlist playing_" in st, st
    await run("ne_status (after stop)", plugin.status("u1"))

    # single play after stop cancels queue
    await run("ne_play_single again", plugin.play_single("u1", "7"))

    # next_track: queue running -> skip; no queue -> message
    plugin.ecmbot_player.is_playing_queue = True
    r = await plugin.next_track("u1")
    assert "Skipped to the next track." in r, r
    await run("ne_next (queue running)", plugin.next_track("u1"))

    plugin.ecmbot_player.is_playing_queue = False
    r = await plugin.next_track("u1")
    assert "No playlist is playing" in r, r
    await run("ne_next (no queue)", plugin.next_track("u1"))

    # play_single_next: queue running -> queued next; no queue -> plays now
    plugin.ecmbot_player.is_playing_queue = True
    r = await plugin.play_single_next("u1", "77")
    assert "Queued" in r and "after the current track" in r, r
    await run("ne_play-next (queue running)", plugin.play_single_next("u1", "77"))

    plugin.ecmbot_player.is_playing_queue = False
    r = await plugin.play_single_next("u1", "77")
    assert r.startswith("▶ Playing"), r
    await run("ne_play-next (no queue)", plugin.play_single_next("u1", "77"))

    # admin commands (mocked request returns code 200)
    await run("ne_login_qr", plugin.login_qr("u1"))
    await asyncio.sleep(0.1)
    await run("ne_login_mobile", plugin.login_mobile("u1", "13800000000"))
    await run("ne_login_captcha", plugin.login_captcha("u1", "1234"))
    await run("ne_logout", plugin.logout("u1"))

    # account info
    plugin.client.login_status = lambda: {
        "code": 200, "account": {}, "profile": None,
    }
    st = await plugin.account_info("u1")
    assert "Not logged in" in st, st
    await run("ne_account-info (not logged in)", plugin.account_info("u1"))

    plugin.client.login_status = lambda: {
        "code": 200,
        "account": {"id": 12345, "userName": "tester", "vipType": 11},
        "profile": {
            "nickname": "tester", "userId": 12345,
            "avatarUrl": "https://p1.music.126.net/avatar.jpg",
            "signature": "hello", "vipType": 11,
        },
    }
    st = await plugin.account_info("u1")
    assert "tester" in st and "12345" in st and "Black-Vinyl VIP" in st, st
    await run("ne_account-info (logged in)", plugin.account_info("u1"))

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
