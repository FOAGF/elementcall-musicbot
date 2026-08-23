"""Tests for gain application (exponential curve + int16 clipping)."""
import numpy as np

from core.util.audio_util import apply_gain, frame2bytes


def main():
    # unity gain: values unchanged
    out = apply_gain(np.array([[1000, -2000]], dtype=np.int16), 1.0)
    assert out.tolist() == [[1000, -2000]], out

    # exponential curve: 0.5 -> 0.25 amplitude (0.5 ** 2)
    out = apply_gain(np.array([[1000, -2000]], dtype=np.int16), 0.5)
    assert out.tolist() == [[250, -500]], out

    # gain > 1 clips to int16 range instead of wrapping around
    out = apply_gain(np.array([[20000, -30000]], dtype=np.int16), 2.0)
    assert out.tolist() == [[32767, -32768]], out

    # frame2bytes uses the same curve (FILE path consistency)
    b = frame2bytes(np.array([[1000]], dtype=np.int16))(0.5)
    assert np.frombuffer(b, dtype=np.int16).tolist() == [250]

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
