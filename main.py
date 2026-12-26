#!/usr/bin/env python3
"""IPTV Playlist Generator — entry point."""
import asyncio
from config import load_config
from m3u_builder import M3UBuilder

try:
    import uvloop
except ImportError:
    uvloop = None

async def main():
    config = load_config()
    builder = M3UBuilder(config)
    await builder.run()

if __name__ == "__main__":
    if uvloop is not None:
        uvloop.install()
    asyncio.run(main())
