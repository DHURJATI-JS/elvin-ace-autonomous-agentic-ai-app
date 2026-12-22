"""Image generation with FLUX (stable-diffusion.cpp ``sd-server``, A1111-compatible API) on the local GPU.

``get_manager().use("flux")`` starts sd-server on demand; FLUX is an EXCLUSIVE GPU runtime, so the model manager
hands the GPU over from the gateway's Gemma (or from ACE-Step) automatically - the hand-over is shown in the
progress lines. Every image is rendered with its own request (so progress can say "Rendering 2/4"), saved as a
PNG in the workspace ``images/`` folder (WorkspaceFile), added to the media library (MediaItem) and returned as a
chat artifact ``{"type": "image", "url", "thumb", "title"}``.

The feature is optional: when FLUX is not installed / switched off, nothing is started and the caller gets a
clear "not available: <reason>" result.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import secrets
from typing import Any

import httpx
import regex as re

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.services import flux_client
from app.services.media import common
from app.services.media.common import MediaError, MediaInputError, Reporter
from app.services.model_manager import FeatureUnavailable, get_manager
from app.services.queue import JobContext, job_handler

logger = logging.getLogger(__name__)

#: Aspect presets (multiples of 64, about one megapixel; "slide" is 16:9 for presentation backgrounds).
ASPECTS: dict[str, tuple[int, int]] = {
    "square": (1024, 1024),
    "landscape": (1216, 832),
    "portrait": (832, 1216),
    "slide": (1024, 576),
}
#: purpose -> (default aspect, style hint appended to the prompt, library category)
PURPOSES: dict[str, tuple[str, str, str]] = {
    "cover": ("square", "album cover art, bold striking composition, rich colours, no text, no lettering",
              "cover art"),
    "slide": ("slide", "presentation slide background, clean uncluttered composition with calm negative space "
                       "for text, soft gradients, no text", "slide background"),
    "background": ("landscape", "wide background image, soft depth of field, calm negative space, no text",
                   "background"),
    "document": ("landscape", "editorial illustration, clean and professional, no text", "illustration"),
    "avatar": ("square", "character portrait avatar, centered head and shoulders, expressive face, "
                         "soft studio light, plain background", "avatar"),
    "wallpaper": ("landscape", "high resolution wallpaper, cinematic lighting, highly detailed", "wallpaper"),
    "poster": ("portrait", "poster art, strong focal point, dramatic lighting, no text", "poster"),
    "general": ("square", "highly detailed, beautiful lighting, sharp focus", "image"),
}
PROMPT_MAX = 1500
RENDER_TIMEOUT_S = 600.0


def normalize_purpose(purpose: str | None) -> str:
    value = (purpose or "").strip().lower()
    for key in PURPOSES:
        if re.search(rf"\b{key}s?\b", value):
            return key
    if re.search(r"\b(?:presentation|deck|powerpoint|slides)\b", value):
        return "slide"
    if re.search(r"\b(?:album|music|song|track|cover art)\b", value):
        return "cover"
    if re.search(r"\b(?:profile picture|character|avatar)\b", value):
        return "avatar"
    return "general"


def styled_prompt(prompt: str, purpose: str) -> str:
    hint = PURPOSES.get(purpose, PURPOSES["general"])[1]
    lowered = prompt.lower()
    if hint.split(",")[0].lower() in lowered:
        return prompt
    return f"{prompt.rstrip(' .,')}, {hint}"


def resolve_aspect(aspect: str | None, purpose: str) -> str:
    value = (aspect or "").strip().lower()
    aliases = {"wide": "landscape", "horizontal": "landscape", "16:9": "slide", "vertical": "portrait",
               "tall": "portrait", "1:1": "square", "presentation": "slide"}
    value = aliases.get(value, value)
    if value in ASPECTS:
        return value
    return PURPOSES.get(purpose, PURPOSES["general"])[0]


def _decode_png(b64: str) -> tuple[bytes, int, int, str, str]:
    """Base64 image from sd-server -> (bytes, width, height, ext, mime); verified with Pillow."""
    raw = b64.split(",", 1)[1] if b64.startswith("data:") else b64
    try:
        data = base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise MediaError(f"FLUX returned undecodable image data ({exc})") from exc
    kind = common.sniff_image(data[:16])
    if kind is None:
        raise MediaError("FLUX returned something that is not an image")
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except Exception as exc:
        raise MediaError(f"FLUX returned a broken image ({exc})") from exc
    return data, width, height, kind[0], kind[1]


async def _txt2img(rt: Any, body: dict[str, Any], say: Any = None) -> dict[str, Any]:
    async with common.runtime_client(RENDER_TIMEOUT_S) as client:
        try:
            resp = await flux_client.txt2img(client, rt, body, say)
        except httpx.TimeoutException as exc:
            raise MediaError(f"FLUX did not answer within {int(RENDER_TIMEOUT_S)} s") from exc
        except httpx.HTTPError as exc:
            raise MediaError(f"could not reach FLUX ({exc.__class__.__name__}: {exc})") from exc
    if resp.status_code >= 400:
        raise MediaError(f"FLUX answered HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise MediaError("FLUX answered with something that is not JSON") from exc
    images = data.get("images") if isinstance(data, dict) else None
    if not images or not isinstance(images[0], str):
        raise MediaError("FLUX returned no image")
    return {"b64": images[0], "info": data.get("info")}


async def render_images(prompt: str, *, reporter: Reporter, count: int = 1, aspect: str | None = None,
                        purpose: str | None = None, title: str | None = None, seed: int | None = None,
                        negative_prompt: str = "", moods: list[str] | None = None, tags: list[str] | None = None,
                        style: bool = True, extra_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Render ``count`` images. Raises MediaUnavailable / MediaInputError / MediaError; partial results are kept."""
    prompt = common.clean_text(prompt, PROMPT_MAX)
    if len(prompt) < 3:
        raise MediaInputError("Describe the image you want (a few words at least).")
    purpose_key = normalize_purpose(purpose)
    aspect_key = resolve_aspect(aspect, purpose_key)
    width, height = ASPECTS[aspect_key]
    count = max(1, min(int(count or 1), LIMITS["images_per_request"]))
    common.require_feature("image")
    full_prompt = styled_prompt(prompt, purpose_key) if style else prompt
    category = PURPOSES[purpose_key][2]
    moods = common.norm_tags(moods or common.guess_moods(prompt), 6)
    base_title = common.clean_text(title, 120) or common.clean_text(prompt, 60)
    steps = int(get_settings().FLUX_STEPS or 6)
    items = []
    errors: list[str] = []
    failures_in_a_row = 0
    await reporter.step(common.handover_text("flux"))
    try:
        async with get_manager().use("flux") as rt:
            for index in range(count):
                reporter.check_cancel()
                label = f"Rendering {index + 1}/{count}" if count > 1 else "Rendering the image"
                await reporter.progress(index / count, f"{label} ({width}x{height}, FLUX)")
                image_seed = (seed + index) if seed is not None else secrets.randbelow(2**31 - 2) + 1
                body = {"prompt": full_prompt, "negative_prompt": negative_prompt or "", "width": width,
                        "height": height, "steps": steps, "cfg_scale": 1.0, "seed": image_seed, "batch_size": 1,
                        "sampler_name": "euler"}
                try:
                    answer = await _txt2img(rt, body, reporter.step)
                    data, real_w, real_h, ext, mime = _decode_png(answer["b64"])
                except MediaError as exc:
                    errors.append(str(exc))
                    failures_in_a_row += 1
                    await reporter.log(f"Image {index + 1} failed: {exc}", level="warn")
                    if failures_in_a_row >= 2:  # the runtime is broken: do not burn time on the rest
                        break
                    continue
                failures_in_a_row = 0
                item_title = base_title if count == 1 else f"{base_title} ({index + 1})"
                row = await common.store_bytes(data, folder="images", stem=item_title, ext=ext, mime=mime,
                                               origin="generated", meta={"generator": "flux"},
                                               user_id=reporter.user_id)
                meta = {"generator": "flux", "width": real_w, "height": real_h, "aspect": aspect_key,
                        "seed": image_seed, "purpose": purpose_key, "category": category, "steps": steps,
                        "job_id": reporter.job_id, **(extra_meta or {})}
                item = await common.create_item(kind="image", title=item_title, file_id=row.id, source="generated",
                                                moods=moods, tags=[*(tags or []), "flux", purpose_key],
                                                prompt=prompt, meta=meta, user_id=reporter.user_id)
                await common.ensure_thumbnail(row)
                items.append((item, row))
    except FeatureUnavailable as exc:
        if not items:
            raise common.MediaUnavailable("image", str(exc)) from exc
        errors.append(str(exc))
    if not items:
        raise MediaError("FLUX could not render the image: " + ("; ".join(errors) or "unknown error"))
    done = f"{len(items)} image{'s' if len(items) != 1 else ''} saved to images/"
    if errors:
        done += f" ({len(errors)} failed)"
    await reporter.progress(1.0, done)
    return {
        "ok": True,
        "kind": "image",
        "items": [common.item_dict(item, row) for item, row in items],
        "media_ids": [item.id for item, _ in items],
        "file_ids": [row.id for _, row in items],
        "paths": [row.path for _, row in items],
        "artifacts": [common.artifact_for(item) for item, _ in items],
        "aspect": aspect_key,
        "size": [width, height],
        "errors": errors,
        "message": done,
        "disclaimer": "AI-generated image - it may be inaccurate; check before you use or share it.",
    }


async def generate_images(prompt: str, *, reporter: Reporter, **kwargs: Any) -> dict[str, Any]:
    """Tool-friendly wrapper: never raises for expected problems, returns {"ok": False, ...} instead."""
    try:
        return await render_images(prompt, reporter=reporter, **kwargs)
    except common.MediaUnavailable as exc:
        return common.unavailable_result(exc)
    except (MediaInputError, MediaError) as exc:
        return {"ok": False, "error": str(exc)}


@job_handler("media.image", lane="interactive", timeout_s=1200, max_attempts=2, title="Image (FLUX)")
async def image_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    reporter = Reporter(ctx, source="media")
    return await render_images(str(payload.get("prompt") or ""), reporter=reporter, count=payload.get("count") or 1,
                               aspect=payload.get("aspect"), purpose=payload.get("purpose"),
                               title=payload.get("title"), moods=payload.get("moods"), tags=payload.get("tags"))
