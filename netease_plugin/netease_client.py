"""Minimal client for the local NeteaseCloudMusicApi server.

Extracted from ``ecmbot_netease_plugin.py`` so the API client is reusable
and independent of the bot plugin.
"""

import base64
import os
import subprocess
import threading
import time

import requests

# How often the background task refreshes the login session.
REFRESH_INTERVAL = 12 * 60 * 60  # every 12 hours
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36")

HERE = os.path.dirname(os.path.abspath(__file__))
COOKIE_FILE = os.path.join(HERE, "cookie.txt")
QR_FILE = os.path.join(HERE, "qr.jpg")


# /song/url accepts comma-separated ids; fetch in chunks of this many.
URL_CHUNK = 100
# Songs examined per batch: the fetcher grabs at most this many urls at a
# time, then narrows the count so the batch plays entirely inside the url
# expiry window (typical 3-5 minute songs -> ~6-10 urls per batch).
BATCH_LIMIT = 10
# Fallback duration (ms) for songs whose length is unknown, so batch sizing
# never over-fetches past the url expiry window.
UNKNOWN_SONG_DURATION_MS = 4 * 60 * 1000

# Attributes that may appear in a Set-Cookie-ish string returned by the API;
# we only keep real cookie pairs (e.g. MUSIC_U=..., __csrf=...).
_COOKIE_ATTRS = {
    "max-age", "expires", "path", "domain", "httponly", "secure",
    "samesite", "priority",
}


class NeteaseClient:
    """Minimal client for the local NeteaseCloudMusicApi server.

    Handles session cookie persistence (``cookie.txt``) and the timestamp /
    ``realIP`` query params the API server requires. ``base_url`` and
    ``real_ip`` are required (there are no built-in defaults): the bot
    supplies them from config.json's ``plugins`` section, so a missing
    entry fails fast at startup instead of silently using a hardcoded value.
    """

    def __init__(self, base_url, real_ip):
        if not base_url:
            raise ValueError(
                "base_url is required: supply the Netease API server URL in "
                "the config.json plugins section (key 'API_URL').")
        # An API_URL without a scheme (e.g. "localhost:3000") is assumed http.
        if "://" not in base_url:
            base_url = "http://" + base_url
        self.base = base_url.rstrip("/")
        # Some servers run behind an IP that NetEase flags ("460 cheating"),
        # which makes /song/url return null; sending a domestic `realIP`
        # fixes it (see the NeteaseCloudMusicApi docs).
        if not real_ip:
            raise ValueError(
                "real_ip is required: supply it in the config.json plugins "
                "section (key 'DEFAULT_REAL_IP').")
        self.real_ip = real_ip
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Referer": "https://music.163.com",
        })
        self._load_cookie()
        # The login auto-refresh runs in its own daemon thread so it works
        # whether or not an asyncio loop is running (the bot constructs us
        # before the loop starts). Enablement lives entirely in this class:
        # an existing session token auto-starts it; save_cookie() starts it;
        # clear_cookie() stops it.
        self._refresh_thread = None   # daemon thread handle
        self._refresh_stop = threading.Event()
        self._refresh_lock = threading.Lock()
        if self.session.headers.get("Cookie"):
            self.start_auto_refresh()  # keep an existing session alive

    # -- helpers ------------------------------------------------------------
    def _ts(self):
        return int(time.time() * 1000)

    def request(self, path, params=None, method="GET", timeout=60):
        """Call an API endpoint. Always appends a timestamp to bypass the
        server's 2-minute URL cache."""
        params = dict(params or {})
        params.setdefault("timestamp", self._ts())
        if self.real_ip:
            params.setdefault("realIP", self.real_ip)
        url = self.base + path
        if method.upper() == "POST":
            resp = self.session.post(url, params=params, timeout=timeout)
        else:
            resp = self.session.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def clean_cookie(raw):
        """Strip Set-Cookie attributes, keep only real name=value pairs."""
        parts = []
        for token in raw.split(";"):
            token = token.strip()
            if not token or "=" not in token:
                continue
            key, _, value = token.partition("=")
            if key.strip().lower() in _COOKIE_ATTRS:
                continue
            parts.append(f"{key.strip()}={value.strip()}")
        return "; ".join(parts)

    def _load_cookie(self):
        if os.path.exists(COOKIE_FILE):
            with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                cookie = f.read().strip()
            if cookie:
                self.session.headers["Cookie"] = cookie

    def save_cookie(self, cookie):
        cookie = self.clean_cookie(cookie)
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(cookie)
        self.session.headers["Cookie"] = cookie
        print(f"Session cookie saved to {COOKIE_FILE}")
        self.start_auto_refresh()  # a fresh login must be kept alive

    def clear_cookie(self):
        if os.path.exists(COOKIE_FILE):
            os.remove(COOKIE_FILE)
        self.session.headers.pop("Cookie", None)
        self.stop_auto_refresh()  # no session left to keep alive

    # -- login auto-refresh -------------------------------------------------
    def refresh_login(self):
        """Call /login/refresh and persist the returned new cookie.

        Returns True on success. Note: per the API docs, QR-login cookies
        cannot be refreshed; those sessions log an error here and keep the
        old cookie.
        """
        try:
            res = self.request("/login/refresh", timeout=30)
        except requests.RequestException as exc:
            print(f"Login refresh failed (network): {exc}")
            return False
        if res.get("code") != 200:
            print(f"Login refresh failed: {res.get('message', res)}")
            return False
        cookie = res.get("cookie")
        if cookie:
            self.save_cookie(cookie)
        print("Login session refreshed; cookie updated.")
        return True

    def start_auto_refresh(self, interval=REFRESH_INTERVAL):
        """Start the background thread that refreshes the login every `interval` seconds.

        Idempotent: if a thread is already running it is returned as-is.
        """
        with self._refresh_lock:
            if self._refresh_thread and self._refresh_thread.is_alive():
                return self._refresh_thread
            self._refresh_stop = threading.Event()
            self._refresh_thread = threading.Thread(
                target=self._auto_refresh_loop,
                args=(interval, self._refresh_stop),
                name="netease-login-refresh",
                daemon=True,
            )
            self._refresh_thread.start()
            return self._refresh_thread

    def stop_auto_refresh(self):
        """Stop the background login-refresh thread (no-op if not running)."""
        with self._refresh_lock:
            thread, self._refresh_thread = self._refresh_thread, None
        if thread and thread.is_alive():
            self._refresh_stop.set()
            thread.join(timeout=5)

    def _auto_refresh_loop(self, interval, stop_event):
        """Every `interval` seconds, refresh the login if one is active."""
        while not stop_event.wait(interval):
            try:
                uid, _ = self.whoami()
                if not uid:
                    continue  # not logged in: nothing to refresh
                self.refresh_login()
            except Exception as exc:
                print(f"Login auto-refresh error: {exc}")

    # -- auth ---------------------------------------------------------------
    def login_status(self):
        res = self.request("/login/status")
        data = res.get("data") or {}
        return data

    def whoami(self):
        """Return (uid, nickname) or (None, None) if not logged in."""
        data = self.login_status()
        if data.get("code") != 200:
            return None, None
        profile = data.get("profile")
        if not profile:
            return None, None
        account = data.get("account") or {}
        uid = profile.get("userId") or account.get("id")
        nickname = profile.get("nickname") or account.get("userName")
        return uid, nickname

    def _save_qr_image(self, png_bytes):
        """Save the QR image to a local .jpg file (converted via ffmpeg).

        Falls back to saving the raw .png if ffmpeg is unavailable.
        """
        tmp_png = os.path.join(HERE, "_qr_tmp.png")
        try:
            with open(tmp_png, "wb") as f:
                f.write(png_bytes)
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", tmp_png,
                 "-vf", "format=gray", "-q:v", "2", QR_FILE],
                check=True,
            )
            return QR_FILE
        except (FileNotFoundError, subprocess.CalledProcessError):
            fallback = os.path.join(HERE, "qr.png")
            with open(fallback, "wb") as f:
                f.write(png_bytes)
            return fallback
        finally:
            if os.path.exists(tmp_png):
                os.remove(tmp_png)

    def login_qr(self):
        """QR-code login: save the QR as a local jpg, poll scan status."""
        key = self.request("/login/qr/key")["data"]["unikey"]
        res = self.request("/login/qr/create", {"key": key, "qrimg": "true"})
        data = res.get("data") or {}
        qrurl = data.get("qrurl", "")

        qrimg = data.get("qrimg")
        saved_path = None
        if qrimg:
            b64 = qrimg.split(",", 1)[-1]
            png = base64.b64decode(b64)
            saved_path = self._save_qr_image(png)
        print(f"Scan the QR code with the NetEase Cloud Music app: {qrurl}")
        if saved_path:
            print(f"QR code saved to: {saved_path}")
        print("Waiting for scan... (Ctrl+C to abort)")

        while True:
            time.sleep(2)
            try:
                res = self.request("/login/qr/check", {"key": key})
            except requests.RequestException:
                continue
            code = res.get("code")
            if code == 800:
                print("QR code expired, please run 'login qr' again.")
                return False
            elif code == 801:
                continue
            elif code == 802:
                print("Scanned! Please confirm on your phone...")
                continue
            elif code == 803:
                cookie = res.get("cookie")
                if cookie:
                    self.save_cookie(cookie)
                print("Login successful.")
                uid, nickname = self.whoami()
                print(f"Logged in as {nickname} (uid {uid})")
                return True
            else:
                print(f"Unexpected status {code}: {res.get('message')}")

    # -- music --------------------------------------------------------------
    def get_playlists(self, uid, limit=100):
        res = self.request("/user/playlist", {"uid": uid, "limit": limit})
        return res.get("playlist") or []

    def get_playlist_songs(self, playlist_id, limit=1000):
        res = self.request("/playlist/track/all", {"id": playlist_id, "limit": limit})
        return res.get("songs") or []

    def get_album_songs(self, album_id, limit=500):
        """Return the songs of an album (via the /album endpoint)."""
        res = self.request("/album", {"id": album_id, "limit": limit})
        return res.get("songs") or []

    def search_songs(self, keywords, limit=30):
        res = self.request("/cloudsearch", {
            "keywords": keywords, "limit": limit, "type": 1,
        })
        return (res.get("result") or {}).get("songs") or []

    def get_song_url(self, song_id, br=320000):
        res = self.request("/song/url", {"id": song_id, "br": br})
        items = res.get("data") or []
        for item in items:
            if str(item.get("id")) == str(song_id):
                return item.get("url") or ""
        return items[0].get("url") or "" if items else ""

    def get_song_detail(self, song_id):
        """Return the song dict for a single id, or None if unknown."""
        res = self.request("/song/detail", {"ids": song_id})
        songs = res.get("songs") or []
        return songs[0] if songs else None


class NeteaseSmartUrlFetcher:
    """Lazy, expiry-aware batch URL fetcher for long Netease queues.

    Netease CDN song urls stop working after a short time (the /song/url
    response carries the exact TTL in its ``expi`` field, ~20-30 minutes), so
    prefetching urls for a whole long queue is wasteful: everything beyond
    the first ~30 minutes of playback would already be dead by the time it
    plays.

    Instead, urls start out as "null" in the queue and are filled batch by
    batch:

    * ``fetch_batch(index)`` looks at the next ~``BATCH_LIMIT`` songs, works
      out the largest prefix of them that plays entirely inside the url
      expiry window (using the songs' real durations and the TTL the API
      reports in ``expi``), fetches those urls in one /song/url request, and
      leaves the rest of the queue with a null url.
    * ``url_for(index)`` returns a live cached url when one exists (no
      network call) and otherwise fetches the batch starting at ``index``.

    Each url is tracked with its own expiry time (from its ``expi`` when the
    API provides it), so paused/skipped playback and loop mode are handled
    correctly: an expired url is simply refetched as part of the next batch.
    """

    def __init__(self, client, br=320000):
        self.client = client
        self.br = br
        self.url_ttl = 20 * 60       # fallback TTL until the API reports one
        self._songs = []             # ordered song dicts, aligned with queue
        self._urls = {}              # song index -> (url, expires_at_ts)
        self._observed_ttl = None    # TTL (seconds) learned from the API's expi

    # -- queue management ----------------------------------------------------
    def reset(self, songs):
        """Start over with a fresh, ordered song list (all urls null)."""
        self._songs = list(songs)
        self._urls = {}
        self._observed_ttl = None

    def extend(self, songs):
        """Append songs to the queue (e.g. ``ne_play-... -a``)."""
        self._songs.extend(songs)

    def mark_fetched(self, index, url):
        """Register a url that was fetched outside the fetcher (ne_play-next)."""
        if 0 <= index < len(self._songs):
            self._urls[index] = (url or "", time.time() + self._effective_ttl())

    # -- helpers -------------------------------------------------------------
    def _effective_ttl(self):
        """TTL in seconds used for sizing/expiry (API-reported, else default)."""
        return self._observed_ttl or self.url_ttl

    def _song_duration(self, song):
        """Play duration in seconds; unknown lengths get a safe default."""
        dur_ms = song.get("dt") or 0
        return (dur_ms or UNKNOWN_SONG_DURATION_MS) / 1000.0

    def _batch_size(self, start_index):
        """Largest N (<= BATCH_LIMIT) such that the batch plays within TTL."""
        ttl = self._effective_ttl()
        total = 0.0
        n = 0
        for song in self._songs[start_index:start_index + BATCH_LIMIT]:
            total += self._song_duration(song)
            if total > ttl:
                break
            n += 1
        return max(n, 1)  # always fetch at least the requested song

    def _fetch_urls(self, start_index, end_index):
        """Fetch urls for songs[start_index:end_index].

        Returns ``{song_index: (url, ttl_or_None)}`` where ttl is the url's
        own ``expi`` (seconds) when the API reports one. Also learns the
        typical TTL for sizing later batches.
        """
        ids = [str(s.get("id")) for s in self._songs[start_index:end_index]]
        out = {}
        for i in range(0, len(ids), URL_CHUNK):
            chunk = ids[i:i + URL_CHUNK]
            res = self.client.request(
                "/song/url", {"id": ",".join(chunk), "br": self.br})
            info = {}
            expi = 0
            for item in res.get("data") or []:
                sid = str(item.get("id"))
                info[sid] = (item.get("url") or "", int(item.get("expi") or 0))
                expi = max(expi, int(item.get("expi") or 0))
            if expi:
                self._observed_ttl = expi
            for j, sid in enumerate(chunk):
                url, item_expi = info.get(sid, ("", 0))
                out[start_index + i + j] = (url, item_expi or None)
        return out

    def _cache_urls(self, fetched):
        """Store fetched urls with their own expiry time."""
        now = time.time()
        for idx, (url, item_ttl) in fetched.items():
            ttl = item_ttl or self._effective_ttl()
            self._urls[idx] = (url, now + ttl)

    # -- public API -----------------------------------------------------------
    def fetch_batch(self, start_index):
        """Fetch and cache the batch of urls beginning at ``start_index``.

        Returns ``(start, end, playable)``: the range of song indices whose
        urls were just fetched, and how many of them are non-empty. Songs
        outside the batch keep a null url.
        """
        if start_index >= len(self._songs):
            return None, None, 0
        end = min(start_index + self._batch_size(start_index), len(self._songs))
        fetched = self._fetch_urls(start_index, end)
        self._cache_urls(fetched)
        playable = sum(1 for _, (url, _) in fetched.items() if url)
        return start_index, end, playable

    def url_for(self, index):
        """Return a live url for the song at ``index``, prefetching a batch if needed.

        Returns ``(url, batch_start, batch_end)``; the range is None when no
        fetch happened (a live url was already cached).
        """
        entry = self._urls.get(index)
        if entry and time.time() < entry[1]:
            return entry[0], None, None
        start, end, _ = self.fetch_batch(index)
        entry = self._urls.get(index)
        return (entry[0] if entry else ""), start, end

    def cached_url(self, index):
        """Return the cached url for the song at ``index`` ('' if none)."""
        entry = self._urls.get(index)
        return entry[0] if entry else ""
