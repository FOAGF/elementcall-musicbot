import asyncio
import subprocess
import logging

def check_ffmpeg_installed():
    try:
        result = subprocess.run(['ffmpeg', '-version'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode == 0:
            logging.info(f"ffmpeg is installed: {result.stdout.splitlines()[0]}")
            return True
    except FileNotFoundError:
        pass
    logging.error("ffmpeg is not installed or not found in PATH.")
    return False


async def start_ffmpeg_proc():
    if not FFMPEG_ENABLED:
        raise EnvironmentError("ffmpeg is not installed or not found in PATH.")

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-f", "mp3",
        "-i", "pipe:0",
        "-af", "dynaudnorm",
        "-f", "wav",
        "-acodec", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",
        "pipe:1"
    ]
    _ffmpeg_proc = await asyncio.create_subprocess_exec(
        *command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL
    )
    return _ffmpeg_proc


FFMPEG_ENABLED = check_ffmpeg_installed()
