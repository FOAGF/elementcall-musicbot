import asyncio
import random
from asyncio import AbstractEventLoop
from core.audio_player import AudioPlayerV2,SourceType
from livekit import rtc
from core.ecmbot_config import ECMBotConfig
from core.ecroom import ECRoom
from logging import Logger

class ECMBotPlayerV1:

    def __init__(self, loop: AbstractEventLoop, bot_config: ECMBotConfig,logger:Logger= None):
        self._loop = loop
        self._is_joined = False
        self._is_paused = False
        self._ecroom = None
        self._room = None
        self.volume = 0.5
        self._bot_config = bot_config
        self._player = None
        self._logger = logger if logger else Logger(__name__)

        # Playlist queue state (sequencing is driven by track completion,
        # not wall-clock timing, so pause/resume works between tracks).
        self._playlist_task = None   # background queue sequencer
        self._queue_items = []       # urls or file paths, in enqueued order
        self._queue_source_types = []  # source type per item
        self._queue_order = []       # play-order indices into _queue_items
        self._queue_index = 0        # current position in _queue_order
        self._queue_loop = False
        self._queue_shuffle = False
        self._skip_requested = False  # set by next_track() to force a skip
        self._item_resolver = None    # optional async fn(item_idx, item) -> fresh item

    async def join_room(self, room_id: str):
        self._logger.info(f"Joining room {room_id} with bot {self._bot_config.bot_id}")
        if self._is_joined:
            self._logger.error("Already joined a room")
            raise Exception("Already joined a room")
        self._ecroom = ECRoom(self._bot_config, room_id,logger=self._logger)
        self._room = await self._ecroom.connect(self._loop)
        # Publish ONE audio track for the whole session. Reusing the same
        # track (and AudioSource) across songs keeps the remote participant's
        # volume control attached to the audible audio.
        self._player = AudioPlayerV2(self._loop,logger=self._logger)
        _source = self._player.source
        _track = rtc.LocalAudioTrack.create_audio_track("Music", _source)
        _options = rtc.TrackPublishOptions()
        _options.source = rtc.TrackSource.SOURCE_MICROPHONE
        self._player.gain = self.volume
        await self._room.local_participant.publish_track(_track, _options)
        self._is_joined = True
        return True

    def leave_room(self):
        if not self._is_joined:
            self._logger.error("Not joined to any room")
            raise Exception("Not joined to any room")
        self.stop()
        self._ecroom.disconnect()
        self._player = None  # session over; join_room() republishes a track
        self._is_joined = False

    async def play_track(self, path_or_url: str, source_type: SourceType):
        if not self._is_joined:
            self._logger.error("Not joined to any room")
            raise Exception("Not joined to any room")
        if not self._player:
            self._logger.error("No audio player initialized (join a room first)")
            raise Exception("No audio player initialized")
        self._player.gain = self.volume
        await self._player.play(path_or_url=path_or_url, source_type=source_type)
        return True

    async def play_playlist(self, items, source_type: SourceType,
                            shuffle: bool = False, loop: bool = False,
                            item_resolver=None):
        """Play a list of urls or file paths sequentially in the background.

        Mirrors play_track(): pass ``SourceType.URL`` for a list of urls or
        ``SourceType.FILE`` for a list of local files. The next track starts
        automatically when the current one actually finishes (end of stream),
        so no duration timing is needed and pause()/resume() work correctly
        between tracks.

        ``item_resolver`` is an optional async callable ``(item_idx, item) ->
        fresh_item`` invoked right before each URL track plays. It lets the
        caller refresh short-lived URLs (e.g. Netease CDN links that expire
        while a long queue is still playing).
        """
        if not self._is_joined:
            self._logger.error("Not joined to any room")
            raise Exception("Not joined to any room")
        self.stop()
        if not items:
            self._logger.warning("play_playlist called with an empty list")
            return False
        self._queue_items = list(items)
        self._queue_source_types = [source_type] * len(items)
        self._queue_shuffle = shuffle
        self._queue_loop = loop
        self._item_resolver = item_resolver
        self._queue_order = list(range(len(self._queue_items)))
        if shuffle:
            random.shuffle(self._queue_order)
        self._queue_index = 0
        self._playlist_task = asyncio.create_task(self._run_playlist())
        return True

    async def _run_playlist(self):
        """Queue sequencer: play each track and wait for it to finish."""
        try:
            while True:
                if not self._is_joined:
                    self._logger.warning("Playlist stopped: left the room")
                    break
                if self._queue_index >= len(self._queue_order):
                    if not self._queue_loop:
                        break
                    self._queue_index = 0
                    if self._queue_shuffle:
                        random.shuffle(self._queue_order)
                item_idx = self._queue_order[self._queue_index]
                item = self._queue_items[item_idx]
                item_type = self._queue_source_types[item_idx]
                if self._item_resolver and item_type == SourceType.URL:
                    try:
                        item = await self._item_resolver(item_idx, item)
                    except Exception as exc:
                        self._logger.error(
                            f"[playlist] url refresh failed for {item}: {exc}")
                try:
                    await self._play_track_and_wait(item, item_type)
                except asyncio.CancelledError:
                    # A CancelledError here is either a skip request
                    # (next_track) or the queue itself being stopped.
                    if self._skip_requested:
                        self._skip_requested = False
                    else:
                        raise
                except Exception as exc:
                    self._logger.error(f"[playlist] failed to play {item}: {exc}")
                self._queue_index += 1
        except asyncio.CancelledError:
            raise
        finally:
            # Only clear the reference if it still points to this task; a
            # stale cancelled task must not clobber a newer queue's handle.
            if self._playlist_task is asyncio.current_task():
                self._playlist_task = None
            self._item_resolver = None

    async def _play_track_and_wait(self, path_or_url: str, source_type: SourceType):
        """Start a track and block until it finishes (or is stopped)."""
        await self.play_track(path_or_url, source_type)
        if self._player:
            await self._player.wait_for_finish()

    def next_track(self):
        """Force-switch to the next track in the playlist queue.

        Stops the current audio; the sequencer then advances. Returns True if
        another track will play, False if there is no next track (playback
        stops).
        """
        if not self.is_playing_queue:
            return False
        self._skip_requested = True
        if self._player:
            self._player.stop()
        if self._queue_loop:
            return True
        return self._queue_index + 1 < len(self._queue_order)

    async def play_single_next(self, item, source_type: SourceType):
        """Insert a track so it plays right after the current one finishes.

        If no queue is playing, starts a one-track queue (plays immediately
        and stops when done).
        """
        if not self.is_playing_queue:
            return await self.play_playlist([item], source_type=source_type)
        insert_at = min(self._queue_index + 1, len(self._queue_order))
        self._queue_items.append(item)
        self._queue_source_types.append(source_type)
        new_index = len(self._queue_items) - 1
        self._queue_order.insert(insert_at, new_index)
        return True

    def append_to_queue(self, items, source_type: SourceType,
                        reshuffle: bool = False):
        """Append tracks to the running queue without stopping playback.

        With ``reshuffle=True`` the currently-playing track stays in place
        and every upcoming track (old remaining + newly appended) is
        shuffled; the current audio keeps playing uninterrupted.
        """
        if not self.is_playing_queue:
            raise ValueError("No queue is playing")
        if not items:
            return False
        new_indices = list(range(len(self._queue_items),
                                 len(self._queue_items) + len(items)))
        self._queue_items.extend(items)
        self._queue_source_types.extend([source_type] * len(items))
        if reshuffle:
            if self._queue_index >= len(self._queue_order):
                # The old queue had just exhausted: restart with the new
                # tracks only (defensive; not observable mid-track).
                self._queue_order = list(new_indices)
                random.shuffle(self._queue_order)
            else:
                current = self._queue_order[self._queue_index]
                upcoming = (self._queue_order[self._queue_index + 1:]
                            + new_indices)
                random.shuffle(upcoming)
                self._queue_order = [current] + upcoming
            self._queue_index = 0
        else:
            self._queue_order.extend(new_indices)
        return True

    def stop(self):
        """Stop the current track and any running playlist queue."""
        if self._playlist_task and not self._playlist_task.done():
            self._playlist_task.cancel()
        self._playlist_task = None
        self._queue_items = []
        self._queue_source_types = []
        self._queue_order = []
        self._queue_index = 0
        self._queue_loop = False
        self._queue_shuffle = False
        self._skip_requested = False
        self._item_resolver = None
        if self._player:
            self._player.stop()
        self._is_paused = False

    def pause_track(self, pause_flag: bool):
        if not self._player:
            self._logger.error("No audio player initialized")
            raise Exception("No audio player initialized")
        if pause_flag and not self._is_paused:
            self._is_paused = True
            self._logger.info("Pausing audio player")
            self._player.pause()
            return
        if not pause_flag and self._is_paused:
            self._is_paused = False
            self._logger.info("Resuming audio player")
            self._player.pause()
        self._logger.warning("Audio player is already in the requested state")

    def adjust_volume(self, volume: float):
        if volume < 0 or volume > 2:
            raise ValueError("Volume must be between 0 and 2")
        self.volume = volume
        if self._player:
            self._player.gain = volume

    @property
    def is_joined(self):
        return self._is_joined

    @property
    def is_paused(self):
        return self._is_paused

    @property
    def is_playing_queue(self):
        """True while the playlist sequencer is running."""
        return self._playlist_task is not None and not self._playlist_task.done()

    @property
    def queue_items(self):
        return self._queue_items

    @property
    def queue_order(self):
        return self._queue_order

    @property
    def queue_index(self):
        return self._queue_index
