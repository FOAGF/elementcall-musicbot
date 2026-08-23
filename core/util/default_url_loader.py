import aiohttp
from aiohttp import ClientTimeout

async def default_url_loader(url: str,chunk_size:int=8192):
    async with aiohttp.ClientSession(timeout=ClientTimeout(total=None)) as session:
        async with session.get(url) as resp:
            async for chunk in resp.content.iter_chunked(chunk_size):
                yield chunk