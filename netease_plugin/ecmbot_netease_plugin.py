"""Netease Cloud Music plugin for the Element Call music bot (ECMBot).

The API client lives in ``netease_client.py`` (``NeteaseClient``); this module
only implements the bot commands that use it.

Commands
--------
User commands:
  ne_list                list the logged-in user's playlists
  ne_list-music <id>     list tracks of a playlist
  ne_search <keyword>    search music by name
  ne_play-single <id>    play one track by id
  ne_play-list-random <id>...  play playlists joined, shuffled (one pass)
  ne_play-list-loop <id>...    play playlists joined, repeatedly
  ne_play-album-random <id>...  play albums joined, shuffled (one pass)
  ne_play-album-loop <id>...    play albums joined, repeatedly
  ne_next                force-switch to the next track in the playlist
  ne_play-next <id>      queue a track to play after the current one
  ne_clear               clear the playlist and stop playback
  ne_status              show current queue and playing track
  ne_account-info        show the currently logged-in Netease account

Admin commands (require admin level >= 2):
  ne_login-qr            start QR-code login (QR saved to qr.jpg)
  ne_login-mobile <phone>  send an SMS captcha to the phone
  ne_login-captcha <code>  finish login with the received captcha
  ne_logout              clear the saved session cookie

Usage as a plugin inside ``ECMBotCommandProcesser``::

    from netease_plugin.ecmbot_netease_plugin import ECMBotNeteaseCommandPlugin
    # base_url/real_ip are required and normally come from config.json's
    # "plugins" section (keys "API_URL" / "DEFAULT_REAL_IP").
    plugin = ECMBotNeteaseCommandPlugin(
        processor.ecmbot_player,
        base_url="http://localhost:3000",
        real_ip="xxx.xxx.xxx.xxx",
    )
    # Share the player instance the processor creates in join_room:
    plugin.ecmbot_player = processor.ecmbot_player
    # Register the plugin's commands with the processor:
    processor.commands.update(plugin.command)
    processor.admin_commands.update(plugin.admin_command)

The processor handles all command dispatch and admin gating; the plugin only
exposes its ``command`` / ``admin_command`` dicts and the Netease services
behind them.
"""

import asyncio

from core.audio_player import SourceType

try:  # package import (project root on sys.path)
    from .netease_client import (
        NeteaseClient, NeteaseSmartUrlFetcher, QR_FILE)
except ImportError:  # script import
    from netease_plugin.netease_client import (
        NeteaseClient, NeteaseSmartUrlFetcher, QR_FILE)


def fmt_song(song):
    """Format a song dict as '[id] name - artist  (album)  m:ss'."""
    artists = "/".join(a.get("name", "") for a in (song.get("ar") or []))
    album = ((song.get("al") or {}).get("name")) or ""
    dur_ms = song.get("dt") or 0
    minutes, seconds = divmod(dur_ms // 1000, 60)
    return (f"[{song.get('id')}] {song.get('name')} - {artists}"
            f"  ({album})  {minutes}:{seconds:02d}")


class ECMBotNeteaseCommandPlugin:
    NAME = "netease_plugin"
    def __init__(self, ecmbot_player, plugin_conf: dict = {}):
        # base_url/real_ip are required (the API client has no defaults):
        # the bot passes them from config.json's "plugins" section
        # ("API_URL" / "DEFAULT_REAL_IP"). Fail fast with a clear message
        # when an enabled plugin is missing them.
        if not plugin_conf.get("base_url") or not plugin_conf.get("real_ip"):
            raise ValueError(
                "ECMBotNeteaseCommandPlugin is enabled but 'API_URL' and "
                "'DEFAULT_REAL_IP' are not set in the 'plugins' section of "
                "config.json. Add them (or set 'enable': false to disable "
                "the plugin).")
        self.ecmbot_player = ecmbot_player
        self.client = NeteaseClient(base_url=plugin_conf["base_url"], real_ip=plugin_conf["real_ip"])
        # NOTE: admin gating is handled by ECMBotCommandProcesser, not here.

        # Smart batch URL fetcher: prefetches just enough urls to keep
        # playing until the CDN urls expire, then fetches the next batch
        # lazily via _refresh_url().
        self._url_fetcher = NeteaseSmartUrlFetcher(self.client)

        self._pending_phone = None   # phone number awaiting its captcha
        self._qr_task = None         # background QR-login poller

        # Playback metadata. Queue sequencing itself is handled by
        # ECMBotPlayerV1.play_playlist(); this state is only for `ne_status`.
        self._queue_playlist_ids = None  # playlist/album ids of the running queue
        self._queue_kind = None      # "playlist" | "album" | None
        self._queue_mode = None      # "random" | "loop"
        self._queue_playable = []    # [(song, url), ...] in playlist order
        self._current_song = None    # song dict currently playing

        self.command = {
            "ne_list": self.usr_list,
            "ne_list-music": self.music_lists,
            "ne_search": self.music_search,
            "ne_play-single": self.play_single,
            "ne_play-list-random": self.play_list_random,
            "ne_play-list-loop": self.play_list_loop,
            "ne_play-album-random": self.play_album_random,
            "ne_play-album-loop": self.play_album_loop,
            "ne_next": self.next_track,
            "ne_play-next": self.play_single_next,
            "ne_clear": self.clear_playback,
            "ne_status": self.status,
            "ne_account-info": self.account_info,
        }
        self.admin_command = {
            "ne_login-qr": self.login_qr,
            "ne_login-mobile": self.login_mobile,
            "ne_login-captcha": self.login_captcha,
            "ne_logout": self.logout,
        }

    def get_commands(self):
        return self.command, self.admin_command

    # ------------------------------------------------------------------ util
    def _require_player(self):
        if not self.ecmbot_player or not self.ecmbot_player.is_joined:
            return "Bot is not in any room. Use `join_room <room-id>` first."
        return None

    def _stop_queue(self):
        """Stop the player's queue and clear local playback state."""
        if self.ecmbot_player:
            self.ecmbot_player.stop()
        self._queue_playlist_ids = None
        self._queue_kind = None
        self._queue_mode = None
        self._queue_playable = []
        self._current_song = None
        self._url_fetcher.reset([])

    def _sync_urls(self, start, end):
        """Copy freshly fetched urls from the smart fetcher into the local
        ``_queue_playable`` mirror (used by status / fallbacks)."""
        if start is None:
            return
        for i in range(start, min(end, len(self._queue_playable))):
            song, _ = self._queue_playable[i]
            self._queue_playable[i] = (song, self._url_fetcher.cached_url(i))

    async def _refresh_url(self, item_idx, old_url):
        """Return a fresh playable URL for the queued track at ``item_idx``.

        If the smart fetcher already holds a live url for this track (i.e. it
        was prefetched as part of a batch sized to fit inside the CDN url
        expiry window), return it directly — no network call. Otherwise the
        smart fetcher fetches the next batch of urls and this track's url is
        returned from it. Falls back to the old url on any failure.
        """
        try:
            _, url = self._queue_playable[item_idx]
        except (IndexError, TypeError):
            return old_url
        try:
            url, start, end = await asyncio.to_thread(
                self._url_fetcher.url_for, item_idx)
            if start is not None:
                self._sync_urls(start, end)
        except Exception:
            return url or old_url or ""
        return url or old_url or ""

    # ------------------------------------------------------------- commands
    async def usr_list(self, user_id: str, *args):
        """List the current user's Netease playlists.
             Usage: ne_list
        """
        if len(args) != 0:
            return "Usage: ne_list"

        try:
            uid, nickname = await asyncio.to_thread(self.client.whoami)
        except Exception as exc:
            return f"API error: {exc}"
        if not uid:
            return ("Not logged in. An admin must run `ne_login-qr` "
                    "or `ne_login-mobile <phone>` first.")

        try:
            playlists = await asyncio.to_thread(self.client.get_playlists, uid)
        except Exception as exc:
            return f"API error: {exc}"
        if not playlists:
            return "No playlists found."

        lines = [f"━━━ 📚 **{nickname}'s Playlists** ━━━", ""]
        for pl in playlists:
            lines.append(f"  [`{pl.get('id')}`] {pl.get('name')}  "
                         f"({pl.get('trackCount')} tracks)")
        lines.extend([
            "",
            "_Tip: `ne_list-music <id>` to see tracks, "
            "`ne_play-list-random <id>` to play._",
        ])
        return "\n".join(lines)

    async def music_lists(self, user_id: str, *args):
        """List the tracks of a Netease playlist.
             Usage: ne_list-music <id>
        """
        if len(args) != 1:
            return "Usage: ne_list-music <id>"
        playlist_id = args[0]

        try:
            songs = await asyncio.to_thread(self.client.get_playlist_songs, playlist_id)
        except Exception as exc:
            return f"API error: {exc}"
        if not songs:
            return f"No songs found in playlist {playlist_id}."

        lines = [f"━━━ 🎶 **Playlist {playlist_id}** — {len(songs)} songs ━━━", ""]
        for song in songs[:50]:
            lines.append(f"  {fmt_song(song)}")
        if len(songs) > 50:
            lines.append(f"  _... and {len(songs) - 50} more_")
        lines.append("")
        lines.append("_Tip: `ne_play-single <track-id>` to play one track._")
        return "\n".join(lines)

    async def music_search(self, user_id: str, *args):
        """Search Netease music by name.
             Usage: ne_search <keyword>
        """
        if len(args) != 1:
            return "Usage: ne_search <keyword>"
        keyword = args[0]

        try:
            songs = await asyncio.to_thread(self.client.search_songs, keyword)
        except Exception as exc:
            return f"API error: {exc}"
        if not songs:
            return f'No results for "{keyword}".'

        lines = [f"━━━ 🔍 **Search: {keyword}** ━━━", ""]
        for song in songs:
            lines.append(f"  {fmt_song(song)}")
        lines.append("")
        lines.append("_Tip: `ne_play-single <track-id>` to play a track._")
        return "\n".join(lines)

    async def play_single(self, user_id: str, *args):
        """Play a single Netease track by id.
             Usage: ne_play-single <track-id>
        """
        if len(args) != 1:
            return "Usage: ne_play-single <track-id>"
        error = self._require_player()
        if error:
            return error
        track_id = args[0]

        self._stop_queue()
        try:
            url = await asyncio.to_thread(self.client.get_song_url, track_id)
        except Exception as exc:
            return f"API error: {exc}"
        if not url:
            return (f"Track {track_id} has no playable URL "
                    f"(unavailable or copyright-restricted).")

        song = None
        try:
            song = await asyncio.to_thread(self.client.get_song_detail, track_id)
        except Exception:
            song = None  # detail is best-effort; still play the track
        self._current_song = song or {
            "id": track_id, "name": f"Track {track_id}", "ar": [], "al": {},
        }

        try:
            await self.ecmbot_player.play_track(url, SourceType.URL)
        except Exception as exc:
            return f"Failed to play: {exc}"
        return f"▶ Playing track {track_id}."

    @staticmethod
    def _parse_append(args):
        """Split command args into (append_flag, ids).

        ``-a`` as the first argument appends to the running queue instead of
        replacing it.
        """
        if args and args[0] == "-a":
            return True, list(args[1:])
        return False, list(args)

    async def play_list_random(self, user_id: str, *args):
        """Play one or more Netease playlists joined together, in random order.
             Usage: ne_play-list-random <list-id> [list-id ...] [-a]
        """
        append, ids = self._parse_append(args)
        if len(ids) < 1:
            return "Usage: ne_play-list-random <list-id> [list-id ...] [-a]"
        return await self._start_collection(
            ids, "playlist", self.client.get_playlist_songs,
            shuffle=True, loop=False, append=append)

    async def play_list_loop(self, user_id: str, *args):
        """Play one or more Netease playlists joined together, in loop.
             Usage: ne_play-list-loop <list-id> [list-id ...] [-a]
        """
        append, ids = self._parse_append(args)
        if len(ids) < 1:
            return "Usage: ne_play-list-loop <list-id> [list-id ...] [-a]"
        return await self._start_collection(
            ids, "playlist", self.client.get_playlist_songs,
            shuffle=False, loop=True, append=append)

    async def play_album_random(self, user_id: str, *args):
        """Play one or more Netease albums joined together, in random order.
             Usage: ne_play-album-random <album-id> [album-id ...] [-a]
        """
        append, ids = self._parse_append(args)
        if len(ids) < 1:
            return "Usage: ne_play-album-random <album-id> [album-id ...] [-a]"
        return await self._start_collection(
            ids, "album", self.client.get_album_songs,
            shuffle=True, loop=False, append=append)

    async def play_album_loop(self, user_id: str, *args):
        """Play one or more Netease albums joined together, in loop.
             Usage: ne_play-album-loop <album-id> [album-id ...] [-a]
        """
        append, ids = self._parse_append(args)
        if len(ids) < 1:
            return "Usage: ne_play-album-loop <album-id> [album-id ...] [-a]"
        return await self._start_collection(
            ids, "album", self.client.get_album_songs,
            shuffle=False, loop=True, append=append)

    async def _start_collection(self, ids, kind, fetch_songs,
                                shuffle=False, loop=False, append=False):
        """Fetch several playlists/albums, join their tracks in input order, and play.

        Song urls are NOT all fetched up front: the smart batch fetcher
        prefetches just the first batch (sized so it plays entirely inside
        the CDN url expiry window, typically ~10 songs) and leaves the rest
        of the queue with a null url. ``_refresh_url`` returns those
        prefetched urls directly and fetches the next batch when the current
        one runs out.

        With ``append=True`` the new tracks are appended to the running queue
        (current audio keeps playing); for shuffle mode the upcoming tracks
        are reshuffled. If no queue is running, behaves like a fresh start.
        """
        error = self._require_player()
        if error:
            return error
        if append and not self.ecmbot_player.is_playing_queue:
            append = False  # nothing to append to: start fresh

        # Join the tracks of all given ids, in the order they were given.
        songs = []
        skipped = []
        for cid in ids:
            try:
                got = await asyncio.to_thread(fetch_songs, cid)
            except Exception as exc:
                skipped.append(f"{cid} ({exc})")
                continue
            if got:
                songs.extend(got)
            else:
                skipped.append(f"{cid} (no songs)")
        if not songs:
            kind_label = kind if len(ids) == 1 else f"{kind}s"
            return f"No songs found in the given {kind_label}."

        if append:
            # Extend the running queue without stopping the current track.
            start = len(self._queue_playable)
            self._queue_playable.extend((s, None) for s in songs)
            self._url_fetcher.extend(songs)
            # Prefetch the first batch of the appended tracks (sized to fit
            # inside the url expiry window); the rest stay null and are
            # resolved lazily by _refresh_url() when playback reaches them.
            try:
                _, end, _ = await asyncio.to_thread(
                    self._url_fetcher.fetch_batch, start)
                self._sync_urls(start, end)
            except Exception:
                pass  # _refresh_url() will retry once the tracks are reached

            self._queue_playlist_ids = (list(self._queue_playlist_ids or [])
                                        + list(ids))
            self._queue_kind = self._queue_kind or kind
            self._queue_mode = self._queue_mode or ("random" if shuffle else "loop")
            try:
                self.ecmbot_player.append_to_queue(
                    [url for _, url in self._queue_playable[start:]],
                    SourceType.URL, reshuffle=shuffle)
            except Exception as exc:
                return f"Failed to append: {exc}"
            mode = "random" if shuffle else "loop"
            kind_label = kind if len(ids) == 1 else f"{kind}s"
            track_label = "track" if len(songs) == 1 else "tracks"
            msg = (f"➕ Appended {len(songs)} {track_label} from "
                   f"{len(ids)} {kind_label} [{', '.join(ids)}] "
                   f"to the current queue ({mode}). `ne_clear` to stop.")
            if skipped:
                msg += f"\n_Note: skipped {', '.join(skipped)}._"
            return msg

        self._stop_queue()
        self._queue_playlist_ids = list(ids)
        self._queue_kind = kind
        self._queue_mode = "random" if shuffle else "loop"
        self._queue_playable = [(s, None) for s in songs]
        self._url_fetcher.reset(songs)

        # Fetch the first batch up front (sized to play entirely before the
        # CDN urls expire); the rest of the queue keeps a null url and is
        # filled by _refresh_url() right before each track plays.
        try:
            _, end, playable = await asyncio.to_thread(
                self._url_fetcher.fetch_batch, 0)
            self._sync_urls(0, end)
        except Exception:
            playable = 0
        if not playable:
            kind_label = kind if len(ids) == 1 else f"{kind}s"
            return f"No playable tracks found in the given {kind_label}."

        try:
            await self.ecmbot_player.play_playlist(
                [url for _, url in self._queue_playable],
                source_type=SourceType.URL,
                shuffle=shuffle, loop=loop,
                item_resolver=self._refresh_url)
        except Exception as exc:
            return f"Failed to start {kind}: {exc}"

        mode = "random" if shuffle else "loop"
        kind_label = kind if len(ids) == 1 else f"{kind}s"
        msg = (f"▶ Starting {mode} playback of {len(ids)} {kind_label} "
               f"[{', '.join(ids)}] "
               f"({len(songs)} tracks, {playable} playable in the first "
               f"batch). `ne_clear` to stop.")
        if skipped:
            msg += f"\n_Note: skipped {', '.join(skipped)}._"
        return msg

    async def next_track(self, user_id: str, *args):
        """Force-switch to the next track in the current playlist.
             Usage: ne_next
        """
        if len(args) != 0:
            return "Usage: ne_next"
        error = self._require_player()
        if error:
            return error
        if not self.ecmbot_player.is_playing_queue:
            return "No playlist is playing."
        has_next = self.ecmbot_player.next_track()
        if has_next:
            return "⏭ Skipped to the next track."
        return "⏹ Skipped; no more tracks — stopped playing."

    async def play_single_next(self, user_id: str, *args):
        """Queue a track to play right after the current one finishes.
             Usage: ne_play-next <track-id>
        """
        if len(args) != 1:
            return "Usage: ne_play-next <track-id>"
        error = self._require_player()
        if error:
            return error
        track_id = args[0]

        try:
            url = await asyncio.to_thread(self.client.get_song_url, track_id)
        except Exception as exc:
            return f"API error: {exc}"
        if not url:
            return (f"Track {track_id} has no playable URL "
                    f"(unavailable or copyright-restricted).")

        song = None
        try:
            song = await asyncio.to_thread(self.client.get_song_detail, track_id)
        except Exception:
            song = None  # detail is best-effort
        song = song or {"id": track_id, "name": f"Track {track_id}", "ar": [], "al": {}}

        was_playing = self.ecmbot_player.is_playing_queue
        await self.ecmbot_player.play_single_next(url, SourceType.URL)
        if was_playing:
            self._queue_playable.append((song, url))
            # Register the track with the smart fetcher too, so its url is
            # served from the cache (and refreshed on expiry) like any other.
            self._url_fetcher.extend([song])
            self._url_fetcher.mark_fetched(len(self._queue_playable) - 1, url)
            return (f"⏭ Queued `{song.get('name')}` to play "
                    f"after the current track.")
        # No queue was running: a one-track queue was started.
        self._queue_playlist_ids = None
        self._queue_kind = None
        self._queue_mode = None
        self._queue_playable = [(song, url)]
        self._url_fetcher.reset([])
        return f"▶ Playing `{song.get('name')}`."

    async def clear_playback(self, user_id: str, *args):
        """Clear the playlist and stop all playback.
             Usage: ne_clear
        """
        if len(args) != 0:
            return "Usage: ne_clear"
        self._stop_queue()  # clears the queue and silences the current track
        return "⏹ Cleared the playlist and stopped playback."

    async def status(self, user_id: str, *args):
        """Show the current music queue and the currently playing track.
             Usage: ne_status
        """
        if len(args) != 0:
            return "Usage: ne_status"

        lines = ["━━━ 🎶 **Playback Status** ━━━", ""]

        # Currently playing track: from the player's queue when a playlist is
        # running, otherwise from a single-track play.
        current = self._current_song
        order = idx = None
        if (self.ecmbot_player and self.ecmbot_player.is_playing_queue
                and self._queue_playable):
            order = list(self.ecmbot_player.queue_order or [])
            idx = self.ecmbot_player.queue_index or 0
            if 0 <= idx < len(order) and 0 <= order[idx] < len(self._queue_playable):
                current = self._queue_playable[order[idx]][0]

        if current:
            artists = "/".join(a.get("name", "") for a in (current.get("ar") or []))
            album = ((current.get("al") or {}).get("name")) or ""
            lines.append(f"**Now Playing:** {current.get('name')} - {artists}"
                         f"  ({album})")
        else:
            lines.append("**Now Playing:** _nothing_")

        lines.append("")
        if order is not None and idx is not None:
            mode = self._queue_mode or "queue"
            kind = self._queue_kind or "playlist"
            pids = list(self._queue_playlist_ids) if self._queue_playlist_ids else ["?"]
            label = f"{kind}s" if len(pids) > 1 else kind
            lines.append(f"**Queue:** {label} `{', '.join(pids)}` · {mode} · "
                         f"{len(self._queue_playable)} tracks")
            lines.append("")
            start = max(0, idx - 5)
            end = min(len(order), idx + 6)
            if start > 0:
                lines.append(f"  _... {start} tracks above_")
            for pos in range(start, end):
                song, _ = self._queue_playable[order[pos]]
                marker = "▶ " if pos == idx else "   "
                lines.append(f"{marker}{pos + 1:3d}. {fmt_song(song)}")
            if end < len(order):
                lines.append(f"  _... {len(order) - end} tracks below_")
        else:
            lines.append("**Queue:** _no playlist playing_")

        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    async def account_info(self, user_id: str, *args):
        """Show which Netease account is currently logged in.
             Usage: ne_account-info
        """
        if len(args) != 0:
            return "Usage: ne_account-info"

        try:
            data = await asyncio.to_thread(self.client.login_status)
        except Exception as exc:
            return f"API error: {exc}"
        if data.get("code") != 200:
            return "Not logged in (login status unavailable)."

        profile = data.get("profile")
        account = data.get("account") or {}
        if not profile:
            return ("Not logged in. An admin must run `ne_login-qr` "
                    "or `ne_login-mobile <phone>` first.")

        lines = ["━━━ 👤 **Netease Account** ━━━", ""]

        nickname = profile.get("nickname") or account.get("userName") or "?"
        lines.append(f"**Nickname:** {nickname}")

        uid = profile.get("userId") or account.get("id")
        if uid:
            lines.append(f"**User ID:** `{uid}`")

        avatar = profile.get("avatarUrl")
        if avatar:
            lines.append(f"**Avatar:** {avatar}")

        signature = profile.get("signature")
        if signature:
            lines.append(f"**Signature:** {signature}")

        # vipType: 0 none, 10 music package, 11 black-vinyl VIP, 20 SVIP
        vip_type = profile.get("vipType") or account.get("vipType") or 0
        vip_label = {
            0: "None", 10: "Music Package", 11: "Black-Vinyl VIP",
            20: "Black-Vinyl SVIP",
        }.get(vip_type, str(vip_type))
        lines.append(f"**VIP:** {vip_label}")

        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    # ----------------------------------------------------------- admin
    async def login_qr(self, user_id: str, *args):
        """Start QR-code login (QR image saved to qr.jpg).
             Usage: ne_login-qr
        """
        if len(args) != 0:
            return "Usage: ne_login-qr"
        if self._qr_task and not self._qr_task.done():
            return "QR login is already in progress."

        self._qr_task = asyncio.create_task(
            asyncio.to_thread(self.client.login_qr))
        return (f"📱 QR login started.\n"
                f"QR image saved to: `{QR_FILE}`\n"
                f"Open the image and scan it with the NetEase Music app "
                f"within 2 minutes. Login completes automatically.")

    async def login_mobile(self, user_id: str, *args):
        """Send an SMS captcha to a phone number.
             Usage: ne_login-mobile <phone>
        """
        if len(args) != 1:
            return "Usage: ne_login-mobile <phone>"
        phone = args[0]
        if not phone.isdigit():
            return "Phone number must be digits."

        try:
            res = await asyncio.to_thread(
                self.client.request, "/captcha/sent",
                {"phone": phone, "ctcode": "86"})
        except Exception as exc:
            return f"API error: {exc}"
        if res.get("code") != 200:
            return f"Failed to send captcha: {res.get('message', res)}"

        self._pending_phone = phone
        return (f"📩 Captcha sent to {phone}. "
                f"Reply with `ne_login-captcha <code>`.")

    async def login_captcha(self, user_id: str, *args):
        """Complete mobile login with the received captcha.
             Usage: ne_login-captcha <code>
        """
        if len(args) != 1:
            return "Usage: ne_login-captcha <code>"
        if not self._pending_phone:
            return "No pending login. Use `ne_login-mobile <phone>` first."
        phone, code = self._pending_phone, args[0]

        try:
            res = await asyncio.to_thread(
                self.client.request, "/login/cellphone",
                {"phone": phone, "captcha": code, "ctcode": "86"},
                timeout=90)
        except Exception as exc:
            return f"API error: {exc}"
        if res.get("code") != 200:
            return f"Login failed: {res.get('message', res)}"

        cookie = res.get("cookie")
        if cookie:
            await asyncio.to_thread(self.client.save_cookie, cookie)
        self._pending_phone = None
        return "✅ Logged in. Try `ne_list`."

    async def logout(self, user_id: str, *args):
        """Log out and clear the saved session cookie.
             Usage: ne_logout
        """
        if len(args) != 0:
            return "Usage: ne_logout"
        self._stop_queue()
        await asyncio.to_thread(self.client.clear_cookie)
        return "Logged out. Session cookie cleared."
