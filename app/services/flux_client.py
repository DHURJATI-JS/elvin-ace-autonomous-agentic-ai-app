"""One call to the FLUX server, with a second and third try when it runs out of memory.

The server answers HTTP 500 ("RAM weight capacity exceeded") when it finds too little room, most of all while the
gateway's Gemma did not leave the GPU (app/services/model_manager.py). The failed attempt makes room itself, because
Windows moves other models out of the way: the next one usually works (training, 2026-12-20)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

__all__ = ["txt2img"]

ATTEMPTS = 3
PAUSE_S = 6.0


async def txt2img(client: httpx.AsyncClient, rt: Any, body: dict[str, Any],
                  say: Callable[[str], Awaitable[None]] | None = None) -> httpx.Response:
    """The server's answer; the last one when every attempt failed. Network errors are the caller's."""
    for attempt in range(1, ATTEMPTS + 1):
        answer = await client.post(f"{rt.base}/sdapi/v1/txt2img", json=body,
                                   headers={"Authorization": f"Bearer {rt.key}"})
        if answer.status_code < 500 or attempt == ATTEMPTS:
            break
        if say is not None:
            await say("FLUX had too little memory, trying again…")
        await asyncio.sleep(PAUSE_S * attempt)
    return answer
