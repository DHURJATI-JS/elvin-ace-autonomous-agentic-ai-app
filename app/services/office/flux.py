"""FLUX images and backgrounds for documents and slides (optional feature).

Uses the image runtime of the model manager (``get_manager().use("flux")`` hands the GPU to sd-server) and its
A1111-compatible API ``POST {rt.base}/sdapi/v1/txt2img``. When FLUX is not installed / switched off
(``feature_status()["image"]["available"] is False``) every entry point raises :class:`FluxUnavailable` with the
reason, the UI disables its buttons and everything else in the office suite keeps working.
Generated pictures are stored in the workspace ``backgrounds/`` (backgrounds) or ``images/`` (pictures) folder.
"""

from __future__ import annotations

import base64
import io
import re
import time
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.files import WorkspaceFile
from app.services import flux_client
from app.services.office import store

#: width x height per aspect (multiples of 64, ~1 megapixel so a render stays fast)
ASPECTS: dict[str, tuple[int, int]] = {"16:9": (1024, 576), "4:3": (1024, 768), "1:1": (1024, 1024),
                                       "portrait": (768, 1024), "a4": (768, 1088), "banner": (1280, 512)}
NEGATIVE = "text, letters, words, watermark, logo, signature, blurry, low quality, jpeg artifacts, deformed"


class FluxUnavailable(store.OfficeError):
    status_code = 503


def status() -> dict[str, Any]:
    from app.services.model_manager import get_manager

    st = get_manager().feature_status().get("image") or {}
    ok = bool(st.get("available"))
    return {"available": ok, "reason": "" if ok else (st.get("reason") or "FLUX is not available on this computer"),
            "state": st.get("state", "stopped")}


def require() -> None:
    st = status()
    if not st["available"]:
        raise FluxUnavailable(f"Image generation (FLUX) is unavailable: {st['reason']}")


def styled_prompt(prompt: str, purpose: str) -> str:
    prompt = " ".join(prompt.split())[:900]
    if purpose == "background":
        return (f"{prompt}. Abstract, elegant presentation background, soft lighting, gentle gradients, plenty of "
                "empty space for text, no text, no letters, high resolution, professional")
    return f"{prompt}. High quality illustration, detailed, professional, no text, no watermark"


async def render(prompt: str, *, aspect: str = "16:9", purpose: str = "background", seed: int | None = None,
                 timeout_s: float = 900) -> bytes:
    """One PNG from FLUX. Raises FluxUnavailable (feature off) or OfficeError (runtime failure)."""
    require()
    from app.services.model_manager import FeatureUnavailable, get_manager

    w, h = ASPECTS.get(aspect, ASPECTS["16:9"])
    body = {"prompt": styled_prompt(prompt, purpose), "negative_prompt": NEGATIVE, "width": w, "height": h,
            "steps": int(get_settings().FLUX_STEPS), "cfg_scale": 1.0, "seed": -1 if seed is None else int(seed),
            "sampler_name": "euler", "batch_size": 1, "n_iter": 1}
    try:
        async with get_manager().use("flux") as rt, httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_s, connect=10.0), trust_env=False) as client:
            resp = await flux_client.txt2img(client, rt, body)
    except FeatureUnavailable as exc:
        raise FluxUnavailable(f"Image generation (FLUX) is unavailable: {exc}") from exc
    except httpx.HTTPError as exc:
        raise store.OfficeError(f"FLUX did not answer: {type(exc).__name__}", 502) from exc
    if resp.status_code >= 400:
        raise store.OfficeError(f"FLUX failed (HTTP {resp.status_code}): {resp.text[:200]}", 502)
    try:
        images = (resp.json() or {}).get("images") or []
        png = base64.b64decode(str(images[0]).split(",", 1)[-1])
    except (ValueError, IndexError, TypeError) as exc:
        raise store.OfficeError("FLUX returned no usable image", 502) from exc
    from PIL import Image

    try:
        with Image.open(io.BytesIO(png)) as img:
            img.verify()
    except Exception as exc:
        raise store.OfficeError("FLUX returned a broken image", 502) from exc
    return png


def file_name(prompt: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", prompt.lower())[:6]
    return f"{'-'.join(words) or 'flux'}-{time.strftime('%Y%m%d-%H%M%S')}.png"


async def save(db: AsyncSession, png: bytes, prompt: str, *, purpose: str = "background",
               project_id: int | None = None) -> WorkspaceFile:
    folder = "backgrounds" if purpose == "background" else "images"
    return await store.store_binary(db, folder=folder, name=file_name(prompt), data=png, mime="image/png",
                                    origin="generated", author="ai", note=f"FLUX: {prompt[:250]}",
                                    meta={"prompt": prompt[:1000], "generator": "flux", "purpose": purpose},
                                    dedupe=False, project_id=project_id)
