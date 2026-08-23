"""Unit tests for the playlist queue logic in ECMBotPlayerV1.

The queue sequencing is driven by track completion (no duration timing), so
these tests simulate tracks that complete immediately or block, verifying
order, shuffle, loop, stop, and that the queue never advances early.
"""
import asyncio

from core.ecmbot_player import ECMBotPlayerV1
from core.audio_player import SourceType


class FakeAudioPlayer:
    def __init__(self):
        self.paused = False

    def pause(self):
        self.paused = not self.paused

    def stop(self):
        pass


class MockConfig:
    bot_id = "@test:example.com"


async def wait_queue_done(player, timeout=2.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while player.is_playing_queue:
        if asyncio.get_event_loop().time() > deadline:
            raise TimeoutError("queue did not finish")
        await asyncio.sleep(0.01)


async def main():
    player = ECMBotPlayerV1(loop=asyncio.get_running_loop(), bot_config=MockConfig())
    player._is_joined = True
    player._player = FakeAudioPlayer()
    played = []
    seen_types = []

    async def instant_wait(item, source_type):
        played.append(item)
        seen_types.append(source_type)
        await asyncio.sleep(0)

    player._play_track_and_wait = instant_wait

    # --- one pass, in order (default source type: URL) ----------------------
    await player.play_playlist(["a", "b", "c"], source_type=SourceType.URL, shuffle=False, loop=False)
    await wait_queue_done(player)
    assert played == ["a", "b", "c"], played
    assert seen_types == [SourceType.URL] * 3, seen_types
    assert player.queue_index == 3
    assert player.is_playing_queue is False
    print("one-pass in order OK:", played)

    # --- shuffle one pass --------------------------------------------------
    played.clear()
    await player.play_playlist(["a", "b", "c", "d", "e"], source_type=SourceType.URL, shuffle=True, loop=False)
    await wait_queue_done(player)
    assert sorted(played) == ["a", "b", "c", "d", "e"], played
    assert len(played) == 5
    assert played != ["a", "b", "c", "d", "e"], "shuffle produced original order"
    print("shuffle one-pass OK:", played)

    # --- loop until stopped ------------------------------------------------
    played.clear()
    await player.play_playlist(["x", "y"], source_type=SourceType.URL, shuffle=False, loop=True)
    await asyncio.sleep(0.05)
    assert len(played) >= 6, played  # x,y,x,y,x,y...
    assert played[:2] == ["x", "y"], played
    player.stop()
    assert player.is_playing_queue is False
    assert player.queue_items == [] and player.queue_order == []
    print("loop + stop OK, first 6:", played[:6])

    # --- file playlist (SourceType.FILE passed through) ---------------------
    played.clear()
    seen_types.clear()
    await player.play_playlist(["/music/a.wav", "/music/b.wav"],
                               source_type=SourceType.FILE,
                               shuffle=False, loop=False)
    await wait_queue_done(player)
    assert played == ["/music/a.wav", "/music/b.wav"], played
    assert seen_types == [SourceType.FILE, SourceType.FILE], seen_types
    assert player.queue_items == ["/music/a.wav", "/music/b.wav"]
    print("file playlist OK:", played)

    # --- queue does not advance until the track finishes --------------------
    played.clear()
    player._player = FakeAudioPlayer()
    gate = asyncio.Event()

    async def blocking_wait(url, source_type):
        played.append(url)
        await gate.wait()

    player._play_track_and_wait = blocking_wait
    await player.play_playlist(["p1", "p2"], source_type=SourceType.URL, shuffle=False, loop=False)
    await asyncio.sleep(0.05)
    assert played == ["p1"], played
    assert player.queue_index == 0, player.queue_index
    print("queue waits for track completion OK")

    # pause/resume does not break the queue
    player._player = FakeAudioPlayer()  # play_playlist -> stop() cleared it
    player.pause_track(True)
    assert player.is_paused
    player.pause_track(False)
    assert not player.is_paused
    gate.set()
    await wait_queue_done(player)
    assert played == ["p1", "p2"], played
    print("pause/resume between tracks OK")

    # --- stop() cancels a running queue -------------------------------------
    played.clear()
    player._player = FakeAudioPlayer()
    gate2 = asyncio.Event()

    async def blocking2(url, source_type):
        played.append(url)
        await gate2.wait()

    player._play_track_and_wait = blocking2
    await player.play_playlist(["q1", "q2"], source_type=SourceType.URL, shuffle=False, loop=True)
    await asyncio.sleep(0.05)
    assert played == ["q1"], played
    player.stop()
    await asyncio.sleep(0.05)
    assert player.is_playing_queue is False
    assert played == ["q1"], played
    print("stop() cancels running queue OK")

    # --- next_track(): reports whether a next track exists --------------------
    played.clear()
    player._player = FakeAudioPlayer()
    gate_n = asyncio.Event()

    async def block_n(item, source_type):
        played.append(item)
        await gate_n.wait()

    player._play_track_and_wait = block_n
    await player.play_playlist(["n1", "n2", "n3"], source_type=SourceType.URL,
                               shuffle=False, loop=False)
    await asyncio.sleep(0.05)
    assert played == ["n1"] and player.queue_index == 0
    assert player.next_track() is True          # n2 exists
    assert player._skip_requested is True
    player.stop()
    assert player.next_track() is False         # no queue playing

    # on the last track of a non-loop queue there is no next -> stop
    player._player = FakeAudioPlayer()
    gate_n2 = asyncio.Event()

    async def block_n2(item, source_type):
        played.append(item)
        await gate_n2.wait()

    player._play_track_and_wait = block_n2
    await player.play_playlist(["z1"], source_type=SourceType.URL,
                               shuffle=False, loop=False)
    await asyncio.sleep(0.05)
    assert player.queue_index == 0 and len(player.queue_order) == 1
    assert player.next_track() is False
    player.stop()

    # loop mode always has a next track
    player._player = FakeAudioPlayer()
    gate_n3 = asyncio.Event()

    async def block_n3(item, source_type):
        played.append(item)
        await gate_n3.wait()

    player._play_track_and_wait = block_n3
    await player.play_playlist(["l1", "l2"], source_type=SourceType.URL,
                               shuffle=True, loop=True)
    await asyncio.sleep(0.05)
    assert player.next_track() is True
    player.stop()
    print("next_track() reports next-track existence OK")

    # --- skip flag converts a cancelled track into an advance -----------------
    played.clear()
    player._player = FakeAudioPlayer()

    async def skip_first(item, source_type):
        played.append(item)
        if item == "s1":
            # s1 plays until a skip is requested (like next_track stopping it)
            while not player._skip_requested:
                await asyncio.sleep(0.01)
            raise asyncio.CancelledError()
        await asyncio.sleep(0)

    player._play_track_and_wait = skip_first
    await player.play_playlist(["s1", "s2", "s3"], source_type=SourceType.URL,
                               shuffle=False, loop=False)
    await asyncio.sleep(0.05)
    assert played == ["s1"], played
    player._skip_requested = True  # simulate next_track() being called
    await wait_queue_done(player)
    assert played == ["s1", "s2", "s3"], played
    print("skip flag advances the queue OK")

    # --- play_single_next(): insert after the current track -------------------
    played.clear()
    player._player = FakeAudioPlayer()
    gate_p = asyncio.Event()

    async def block_p(item, source_type):
        played.append(item)
        await gate_p.wait()

    player._play_track_and_wait = block_p
    await player.play_playlist(["a", "b", "c"], source_type=SourceType.URL,
                               shuffle=False, loop=False)
    await asyncio.sleep(0.05)
    assert played == ["a"] and player.queue_index == 0
    assert await player.play_single_next("X", SourceType.URL) is True
    assert player.queue_items == ["a", "b", "c", "X"], player.queue_items
    assert player.queue_order == [0, 3, 1, 2], player.queue_order
    player.stop()

    # play_single_next with no queue starts a one-track queue
    assert player.next_track() is False
    await player.play_single_next("only", SourceType.URL)
    await asyncio.sleep(0.05)
    assert player.is_playing_queue is True
    assert player.queue_items == ["only"]
    player.stop()
    print("play_single_next() insertion / one-track queue OK")

    # --- play_track reuses the session player (one published track) -----------
    class ReusablePlayer:
        def __init__(self):
            self.played = []
            self.gain = 0.5

        async def play(self, path_or_url, source_type, **kwargs):
            self.played.append(path_or_url)

        def stop(self):
            pass

    player._is_joined = True
    rp = ReusablePlayer()
    player._player = rp
    await player.play_track("u1.mp3", SourceType.URL)
    await player.play_track("u2.mp3", SourceType.URL)
    assert player._player is rp, "play_track must reuse the session player"
    assert rp.played == ["u1.mp3", "u2.mp3"], rp.played
    print("play_track reuses the session player OK")

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
