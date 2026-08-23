import asyncio
import time
from logging import Logger
from typing import AsyncGenerator, Callable, Any
from enum import Enum
import pydub
import numpy as np
from livekit import rtc

from core.util.audio_util import audio2frames, frame2bytes, url_audio2frames, apply_gain
from core.util.default_url_loader import default_url_loader
from core.util.ffmpeg_util import start_ffmpeg_proc


class SourceType(Enum):
    FILE = 1
    URL = 2
    URL_LIVE = 3


class AudioPlayerV2:
    def __init__(self, loop, frame_time: int = 500, chunk_size: int = 8192, logger: Logger = None):
        self._loop = loop
        self.source = None
        self._task = None
        self._ffmpeg_proc = None  # current ffmpeg subprocess (url playback)
        self._zombies = set()     # ffmpeg Process refs awaiting watcher reap
        self.frame_generator: AsyncGenerator[bytes, Any]
        self.sample_rate = 44100
        self.num_channels = 2
        self.source = rtc.AudioSource(self.sample_rate, self.num_channels, loop=self._loop)
        self.frame_time = frame_time
        self.chunk_size = chunk_size
        self._is_paused = False
        self.gain = 1.0
        self.logger = logger if logger else Logger(__name__)

    def _load_from_audio_segment(self, audio_segment: pydub.AudioSegment):
        self.sample_rate = audio_segment.frame_rate
        self.num_channels = audio_segment.channels
        self.frame_generator = audio2frames(audio_segment.raw_data, self.sample_rate, self.num_channels,
                                            int(audio_segment.frame_count()))

    async def _load_from_file(self, file_path: str):
        # Non-wave file will require ffmpeg installed
        try:
            audio = pydub.AudioSegment.from_file(file_path)
            self._load_from_audio_segment(audio)
        except Exception as e:
            raise Exception(f"Error loading audio file {file_path}: {e}")

        async def _call_back():
            pass

        return _call_back

    async def _load_from_url(self, url: str, chunk_size: int = 8192):
        """
        self.sample_rate = 44100
        self.num_channels = 2
        self.source = rtc.AudioSource(self.sample_rate, self.num_channels, loop=self._loop)
        """
        try:
            _ffmpeg_proc = await start_ffmpeg_proc()
            self._ffmpeg_proc = _ffmpeg_proc

            async def _prepared_func():
                return asyncio.gather(
                    url_audio2frames(_ffmpeg_proc, default_url_loader(url, chunk_size)),
                    self._play_track_2(_ffmpeg_proc)
                )

            return _prepared_func

        except Exception as e:
            raise Exception(f"Error: {e}")


    async def play(self, path_or_url: str, source_type: SourceType, chunk_size: int = 44100 * 4,
                   _func: Callable[[str, int], AsyncGenerator[bytes, Any]] = default_url_loader):

        # This player (and its published track) is reused for every song, so
        # stop whatever is currently playing before starting the new track.
        was_running = bool(self._task and not self._task.done())
        if was_running:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # Re-raise only if *this* task is being cancelled too (a real
                # queue stop). A plain CancelledError from the old track we
                # just cancelled is expected and fine to swallow.
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass
        self._cleanup_ffmpeg(terminate=was_running)

        match source_type:
            case SourceType.FILE:
                await self._load_from_file(path_or_url)
                self._task = asyncio.create_task(self._play_track_1(self.frame_generator))
            case SourceType.URL | SourceType.URL_LIVE:
                self._task = await (await self._load_from_url(path_or_url, chunk_size))()

        self.logger.info("Start playing audio")

    def _cleanup_ffmpeg(self, terminate: bool = False):
        """Release the current ffmpeg subprocess without racing the child watcher.

        The Process object stays strongly referenced (``self._zombies`` plus the
        reaper task) until the event loop's child watcher has reaped it, so GC's
        ``Popen.__del__`` can never beat the watcher to ``waitpid`` — that race
        produced the "child process pid ... exit status already read: will report
        returncode 255" warnings and could strand the queue with a swallowed
        CancelledError.

        ``terminate=True`` SIGTERMs a still-running ffmpeg (a real stop/skip);
        a naturally-finished process is just handed to the reaper.
        """
        proc, self._ffmpeg_proc = self._ffmpeg_proc, None
        if proc is None:
            return
        if terminate and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        self._zombies.add(proc)
        self._loop.create_task(self._reap_ffmpeg(proc))

    async def _reap_ffmpeg(self, proc):
        """Wait for the child watcher to reap an ffmpeg process, then drop it."""
        try:
            await proc.wait()
        except Exception:
            pass
        finally:
            self._zombies.discard(proc)

    async def _play_track_1(self, frame_generator: AsyncGenerator[Callable[[float],bytes], Any]):
        while True:
            if self._is_paused:
                await asyncio.sleep(0.5)
                continue
            try:
                _frame = await anext(frame_generator)
                await self._play_frame(_frame(self.gain))
            except StopIteration | StopAsyncIteration | ValueError as e:
                self.logger.info("Reached end of audio file")
                print(f"{e}")
                break
            except Exception as e:
                raise e

    async def _play_track_2(self, _ffmpeg_proc):
        _blocksize = 44100 * 2 # sample_rate * num_channels * sizeof(int16)
        _frame = b''
        _played = 0
        while True:
            if self._is_paused:
                await asyncio.sleep(0.5)
                continue
            if _ffmpeg_proc.stdout.at_eof():
                break
            _chunk = await _ffmpeg_proc.stdout.read(8192)
            if not _chunk:
                continue  # EOF raced with at_eof(); the loop breaks next round
            _frame += _chunk
            if len(_frame) < _blocksize:
                continue
            try:
                await self._play_frame(
                    apply_gain(
                        np.frombuffer(_frame[:_blocksize], dtype=np.int16)
                        .reshape(-1, self.num_channels),
                        self.gain,
                    ).tobytes())
                _frame = _frame[_blocksize:]
                _played += _blocksize
            except Exception as e:
                raise e
        # End-of-track sanity: a track that produced no audio (dead/expired
        # URL, ffmpeg crash) must not pass as a clean, finished track.
        rc = _ffmpeg_proc.returncode
        if _played == 0:
            raise RuntimeError(f"Track produced no audio (ffmpeg returncode {rc})")
        if rc not in (None, 0, -15, 255):
            self.logger.warning(
                f"ffmpeg exited with code {rc} after {_played} bytes")

    async def _play_frame(self, frame):
        audio_frame = rtc.AudioFrame(frame, self.sample_rate, self.num_channels,
                                     self.sample_rate // self.num_channels)
        await self.source.capture_frame(audio_frame)

    def pause(self):
        self._is_paused = not self._is_paused
        self.logger.info(f"Audio player {'paused' if self._is_paused else 'resumed'}")

    async def wait_for_finish(self):
        """Wait until the current track finishes naturally (or is stopped).

        While paused, the playback task stays alive, so awaiting this method
        blocks until the track is resumed and actually reaches its end.
        """
        if self._task and not self._task.done():
            await self._task

    def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            self.logger.info("Audio playback stopped")
        else:
            self.logger.warning("Cannot stop audio player or it has already completed.")
        self._cleanup_ffmpeg(terminate=True)
