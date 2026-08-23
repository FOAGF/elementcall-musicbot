from typing import AsyncGenerator, Any

import numpy as np

DEFAULT_NUM_CHANNELS = 2
DEFAULT_SAMPLE_RATE = 48000


def audio2frames(audio_buffer, sample_rate: int,
                 n_channels: int, n_frames: int):
    _frame_size = sample_rate // n_channels
    _audio_data = np.frombuffer(audio_buffer, dtype=np.int16)
    _audio_data = _audio_data.reshape(-1, n_channels)

    async def frames_generator():
        for i in range(0, n_frames):
            _frame = _audio_data[i * _frame_size:(i + 1) * _frame_size]
            yield frame2bytes(_frame)

    return frames_generator()


def apply_gain(frame, gain: float):
    """Apply gain to an int16 frame array and clip back to int16 range.

    Uses the same exponential curve (``gain ** 2``) as ``frame2bytes`` so
    file and url playback are consistent. Clipping prevents int16
    wraparound distortion when the gain exceeds 1.
    """
    return np.clip(frame.astype(np.float32) * (gain ** 2), -32768, 32767).astype(np.int16)


def frame2bytes(_frame):
    # Apply gain in exponential way
    return lambda _gain: apply_gain(_frame, _gain).tobytes()


async def url_audio2frames(_ffmpeg_proc, _gen: AsyncGenerator[bytes, Any]):
    try:
        async for _chunk in _gen:
            _ffmpeg_proc.stdin.write(_chunk)
            await _ffmpeg_proc.stdin.drain()
    except Exception as e:
        raise e
    finally:
        _ffmpeg_proc.stdin.close()
