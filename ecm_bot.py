import asyncio
import logging
import signal
from core.util.ffmpeg_util import FFMPEG_ENABLED
from core.ecmbot_client import ECMBotClient

if __name__ == "__main__":
    if not FFMPEG_ENABLED:
        raise Exception("Could not find ffmpeg. Please install ffmpeg and ensure it is in your system PATH.")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s[%(levelname)s]: %(message)s",
        force=True,
    )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    b = ECMBotClient("config.json")

    def signal_handler(sig, frame):
        b.stop = True

    signal.signal(signal.SIGINT, signal_handler)

    task = loop.create_task(b.start())
    taskstop = loop.create_task(b.logout())
    loop.run_forever()
