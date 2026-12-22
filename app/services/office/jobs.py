"""Queue jobs of the office suite and the runners shared with the agent tools.

* ``office.create``     - a brief (AI), rows or ready slide specs -> a complete new document / sheet / deck with
                          optional FLUX pictures, saved all-or-nothing as version 1 - only when the spec says done=true.
* ``office.edit``       - an instruction -> an atomic edit batch -> a new version (author "ai"). Picture ops
                          (insert_image / set_background_image) get their picture painted with FLUX or looked up in
                          the workspace first; if the edit is then refused, the painted pictures go to the recycle bin.
* ``office.background`` - a FLUX background / picture stored in backgrounds/ or images/; with ``count`` (1-4) it
                          paints candidates one after another through the media images service and pushes each to the
                          editor as it arrives (``office.flux.candidate`` events) so the user can pick one.

Refusals (AI answer not complete or invalid, invalid edit, FLUX unavailable, stale version) fail the job with a clear
message and are never retried (``ValueError``); an unreachable model may be retried once by the queue.
"""

from __future__ import annotations

import contextlib
import io
import logging
import re
from typing import Any

from app.db.session import get_sessionmaker
from app.services.activity import log_activity
from app.services.office import ai, flux, model, store
from app.services.queue import JobContext, job_handler

logger = logging.getLogger(__name__)


class OfficeJobError(ValueError):
    """A refusal shown to the user as the job's error (ValueError: the queue does not retry it)."""


class Reporter:
    """Progress lines (terminal, chat steps, Dynamic Island) from a job, a tool call or nothing."""

    def __init__(self, ctx: Any = None, *, user_id: int | None = None, chat_id: int | None = None,
                 job_id: str | None = None, source: str = "office") -> None:
        self.ctx = ctx
        self.user_id = getattr(ctx, "user_id", None) if ctx is not None else None
        self.user_id = self.user_id if self.user_id is not None else user_id
        self.chat_id = getattr(ctx, "chat_id", None) if ctx is not None else None
        self.chat_id = self.chat_id if self.chat_id is not None else chat_id
        self.job_id = getattr(ctx, "job_id", None) if ctx is not None else None
        self.job_id = self.job_id or job_id
        self.source = source

    async def _terminal(self, message: str, level: str) -> None:
        job_id = self.job_id if isinstance(self.ctx, JobContext) else None
        await log_activity(message, level=level, source=self.source, job_id=job_id, user_id=self.user_id)

    async def step(self, message: str) -> None:
        fn = getattr(self.ctx, "step", None)
        if callable(fn):
            await fn(message)
        else:
            await self._terminal(message, "step")

    async def progress(self, value: float, message: str | None = None) -> None:
        fn = getattr(self.ctx, "progress", None)
        if callable(fn):
            await fn(max(0.0, min(1.0, value)), message)
        elif message:
            await self.step(message)

    async def log(self, message: str, level: str = "info") -> None:
        if isinstance(self.ctx, JobContext):
            await self.ctx.log(message, level=level, source=self.source)
            return
        fn = getattr(self.ctx, "log", None)
        if callable(fn) and level in ("info", "ok"):
            await fn(message)
        else:
            await self._terminal(message, level)

    async def warn(self, message: str) -> None:
        await self.log(message, "warn")


def _png_size(data: bytes) -> tuple[int, int]:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            return int(img.width), int(img.height)
    except Exception:  # noqa: BLE001 - FLUX already verified the PNG; fall back to its 16:9 default size
        return 1024, 576


async def grant_to_chat(db: Any, chat_id: int | None, file_id: int) -> None:
    """The chat that created a file may keep working on it (creator access)."""
    if not chat_id:
        return
    with contextlib.suppress(Exception):
        from app.services.file_ops import grant

        await grant(db, int(chat_id), [int(file_id)])


def _clean_title(title: Any) -> str:
    return " ".join(str(title or "").split())[:200]


def _slide_item(obj: dict[str, Any], number: int) -> dict[str, Any]:
    """A slide object from a tool call, reduced to the known fields (strictly validated afterwards)."""
    known = ai.SLIDE_ITEM_SCHEMA["properties"]
    item = {k: v for k, v in obj.items() if k in known}
    if "bullets" not in item and isinstance(obj.get("points"), list):
        item["bullets"] = obj["points"]
    item.setdefault("title", str(obj.get("heading") or obj.get("name") or f"Slide {number}")[:200])
    item.setdefault("layout", "title" if number == 1 and not item.get("bullets") else
                    ("title-content" if item.get("bullets") else "title-only"))
    return item


# =========================================================================== create
async def create_from_brief(reporter: Reporter, *, kind: str, title: str = "", brief: str = "",
                            theme: str | None = None, images: bool = False, flux_backgrounds: bool = False,
                            rows: list[list[Any]] | None = None, slides: list[Any] | None = None,
                            project_id: int | None = None, user_id: int | None = None, chat_id: int | None = None,
                            effort: str = "medium") -> dict[str, Any]:
    """Create a complete office file (all-or-nothing). Raises AiRejected / OfficeJobError / store.OfficeError."""
    if kind not in model.KINDS:
        raise OfficeJobError(f"Unknown kind {kind!r} - choose doc, sheet or slides.")
    title = _clean_title(title)
    brief = str(brief or "").strip()[:4000]
    theme_key = ai.pick_theme(kind, theme) if theme else None
    label = model.KINDS[kind]["label"].lower()
    warnings: list[str] = []
    summary = ""
    requests: list[dict[str, Any]] = []
    await reporter.progress(0.05, f"Creating a {label}: {(title or brief)[:70]}")
    try:
        if kind == "sheet" and rows:
            await reporter.step(f"Building the spreadsheet from {len(rows)} row(s)…")
            content = ai.sheet_from_rows(title or "Table", rows)
            spec_done = True
            summary = f"Spreadsheet with {max(0, len(rows) - 1)} data row(s)."
        else:
            spec: dict[str, Any] | None = None
            outline: list[str] | None = None
            if kind == "slides" and slides:
                objects = [s for s in slides if isinstance(s, dict)]
                if objects and len(objects) == len(slides):
                    await reporter.step(f"Designing {len(objects)} slide(s) from the given outline…")
                    given: dict[str, Any] = {"done": True, "title": title or "Presentation",
                                             "slides": [_slide_item(o, n) for n, o in enumerate(objects, 1)]}
                    if theme_key in model.SLIDE_THEMES:
                        given["theme"] = theme_key
                    spec = ai.validate_spec("slides", given)
                else:
                    outline = [str(s.get("title", "") if isinstance(s, dict) else s)[:200] for s in slides][:30]
            if spec is None:
                if not brief and not title and not outline:
                    raise OfficeJobError("Describe what the AI should create - nothing was saved.")
                await reporter.step(f"Writing the {label} with the AI…")
                spec = await ai.generate_spec(kind, title=title, brief=brief, theme=theme_key, outline=outline,
                                              effort=effort, log=reporter.warn)
            await reporter.progress(0.45, f"The AI planned the {label} - building it")
            content, requests = ai.content_from_spec(kind, spec, title=title or None, theme=theme_key,
                                                     backgrounds=bool(flux_backgrounds))
            spec_done = spec.get("done") is True
            summary = str(spec.get("summary") or spec.get("notes") or "")[:500]
    except model.OfficeFormatError as exc:
        raise OfficeJobError(f"The AI answer could not be turned into a valid {label} ({exc}) - nothing was saved.") \
            from exc
    created: list[int] = []
    want_flux = (kind == "doc" and images) or (kind == "slides" and flux_backgrounds)
    if want_flux and requests:
        status = flux.status()
        if not status["available"]:
            warnings.append(f"FLUX is unavailable ({status['reason']}) - created without generated pictures.")
        else:
            dark = model.slide_theme(content.get("theme")).get("dark", True) if kind == "slides" else True
            for n, req in enumerate(requests, 1):
                purpose = "background" if req["mode"] == "slide-bg" else "image"
                aspect = "portrait" if req["mode"] == "slide-image" else "16:9"
                await reporter.step(f"FLUX {purpose} {n}/{len(requests)}: {req['prompt'][:60]}")
                try:
                    png = await flux.render(req["prompt"], aspect=aspect, purpose=purpose)
                    async with get_sessionmaker()() as db:
                        saved = await flux.save(db, png, req["prompt"], purpose=purpose, project_id=project_id)
                        saved_id = saved.id
                    created.append(saved_id)
                    ai.apply_image(kind, content, req, store.media_url(saved_id), _png_size(png),
                                   dim=0.35 if dark else 0.0)
                except flux.FluxUnavailable as exc:
                    warnings.append(f"Pictures skipped: {exc.message}")
                    break
                except Exception as exc:  # noqa: BLE001 - one failed picture never fails the whole file
                    warnings.append(f"Picture {n} skipped: {getattr(exc, 'message', None) or exc}")
                await reporter.progress(0.5 + 0.4 * n / len(requests))
    try:
        await reporter.step(f"Saving the {label} (version 1)…")
        async with get_sessionmaker()() as db:
            wf = await store.create(db, kind=kind, content=content, author="ai", note="Created by AI", origin="ai",
                                    project_id=project_id, done=spec_done, title=content.get("title"),
                                    user_id=user_id)
            info = store.file_info(wf)
            await grant_to_chat(db, chat_id, wf.id)
    except BaseException:
        if created:
            with contextlib.suppress(Exception):
                async with get_sessionmaker()() as db:
                    await store.purge_created(db, created)
        raise
    await store.announce(user_id, "create", wf, author="ai")
    await reporter.log(f"Created {info['name']} ({label}, version 1)", "ok")
    return {"ok": True, "file_id": wf.id, "kind": kind, "title": info["title"], "name": info["name"],
            "path": info["path"], "url": info["url"], "present_url": info.get("present_url"),
            "version": wf.version_count, "warnings": warnings, "summary": summary, "pictures": len(created)}


# =========================================================================== edit
_PICTURE_WORDS = re.compile(r"\b(?:pictures?|images?|photos?|backgrounds?|backdrop|illustrations?|logo|wallpaper|"
                            r"flux|paint(?:ed|ing)?|drawing|artwork)\b", re.I)


async def _workspace_pictures(limit: int = 10) -> list[str]:
    """Newest workspace pictures as "#id name" (shown to the model when the instruction is about pictures)."""
    async with get_sessionmaker()() as db:
        rows, _more = await store.list_media(db, limit=limit)
        return [f"#{r.id} {r.name}" for r in rows]


_GENERIC_WORDS = frozenset({"the", "and", "with", "from", "for", "our", "this", "that", "file", "workspace",
                            "picture", "pictures", "image", "images", "photo", "photos",
                            "png", "jpg", "jpeg", "webp", "gif", "bmp"})


async def _find_picture(db: Any, ref: str) -> Any:
    """A workspace picture by "#id" / id, part of its file name, or ALL the distinctive words of the reference
    ("the harbour sunset picture" -> a name holding "harbour" and "sunset"). Raises OfficeJobError."""
    text = ref.strip()
    m = re.fullmatch(r"#?([0-9]{1,12})(?:\s.*)?", text)
    if m:
        with contextlib.suppress(store.NotFound):
            return await store.media_file(db, int(m.group(1)))
    rows, _more = await store.list_media(db, q=text[:100], limit=1)
    if rows:
        return rows[0]
    words = sorted({w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _GENERIC_WORDS},
                   key=len, reverse=True)[:6]
    if words:
        rows, _more = await store.list_media(db, q=words[0], limit=200)
        for wf in rows:
            if all(w in wf.name.lower() for w in words[1:]):
                return wf
    raise OfficeJobError(f"No workspace picture matches {text[:80]!r} - nothing was changed.")


async def resolve_pictures(reporter: Reporter, kind: str, ops: list[dict[str, Any]], *, created: list[int],
                           project_id: int | None = None) -> dict[int, dict[str, Any]]:
    """Pictures of the picture ops of an edit batch: painted with FLUX (stored in backgrounds/ or images/, their ids
    appended to ``created``) or looked up in the workspace. {op index: {"src", "w", "h"}}."""
    wanted = []
    for i, op in enumerate(ops):
        try:
            request = ai.picture_request(op)
        except Exception:  # noqa: BLE001 - an invalid op is reported by apply_edits with its position
            request = None
        if request is not None:
            wanted.append((i, op, request))
    media: dict[int, dict[str, Any]] = {}
    paints = [w for w in wanted if "prompt" in w[2]]
    if paints:
        status = flux.status()
        if not status["available"]:
            raise OfficeJobError(f"FLUX is unavailable ({status['reason']}) - nothing was changed.")
    painted = 0
    for i, op, request in wanted:
        purpose = "background" if op["op"] == "set_background_image" else "image"
        if "prompt" in request:
            painted += 1
            await reporter.step(f"FLUX {purpose} {painted}/{len(paints)}: {request['prompt'][:60]}")
            png = await flux.render(request["prompt"], aspect=ai.picture_aspect(kind, op), purpose=purpose)
            async with get_sessionmaker()() as db:
                saved = await flux.save(db, png, request["prompt"], purpose=purpose, project_id=project_id)
                saved_id = saved.id
            created.append(saved_id)
            width, height = _png_size(png)
            media[i] = {"src": store.media_url(saved_id), "w": width, "h": height}
        else:
            async with get_sessionmaker()() as db:
                wf = await _find_picture(db, request["image"])
                data = await store.read_binary(wf)
                pic_id, pic_name = wf.id, wf.name
            await reporter.step(f"Using the workspace picture {pic_name}")
            width, height = _png_size(data)
            media[i] = {"src": store.media_url(pic_id), "w": width, "h": height}
    return media


async def edit_with_instruction(reporter: Reporter, *, file_id: int, instruction: str,
                                base_version: int | None = None, user_id: int | None = None,
                                effort: str = "medium") -> dict[str, Any]:
    """AI edit batch applied all-or-nothing as a new version. Raises AiRejected / EditRejected / OfficeJobError."""
    instruction = str(instruction or "").strip()[:2000]
    if len(instruction) < 2:
        raise OfficeJobError("Tell the AI what to change - nothing was changed.")
    async with get_sessionmaker()() as db:
        wf = await store.get_file(db, int(file_id))
        kind = store.kind_of(wf) or "doc"
        content = await store.load(db, wf)
        version = int(wf.version_count or 0)
        name = wf.name
        project_id = wf.project_id
    if base_version is not None and int(base_version) != version:
        raise OfficeJobError(f"{name} changed since the edit was requested (it is now version {version}, the edit "
                             f"was for version {base_version}) - nothing was changed. Please try again.")
    await reporter.step(f"Reading {name} and asking the AI for the changes…")
    flux_ok = bool(flux.status()["available"])
    pictures = await _workspace_pictures() if _PICTURE_WORDS.search(instruction) else None
    spec = await ai.generate_edit(kind, content, instruction, effort=effort, log=reporter.warn, flux_ok=flux_ok,
                                  pictures=pictures)
    count = len(spec["ops"])
    summary = " ".join(str(spec.get("summary") or f"{count} change(s)").split())[:240]
    created: list[int] = []
    try:
        media = await resolve_pictures(reporter, kind, spec["ops"], created=created, project_id=project_id)
        new_content = ai.apply_edits(kind, content, spec["ops"], media=media, flux_ok=flux_ok)
        await reporter.progress(0.8, f"Applying {count} change(s): {summary}")
        try:
            async with get_sessionmaker()() as db:
                wf = await store.get_file(db, int(file_id))
                res = await store.save(db, wf, new_content, base_version=version, author="ai",
                                       note=f"AI edit: {summary}"[:300], done=spec.get("done") is True,
                                       user_id=user_id)
        except store.Conflict as exc:
            raise OfficeJobError(f"{name} was saved somewhere else while the AI was working - nothing was changed. "
                                 "Please try again.") from exc
    except BaseException:
        if created:  # all-or-nothing: pictures painted for a refused edit go to the recycle bin
            with contextlib.suppress(Exception):
                async with get_sessionmaker()() as db:
                    await store.purge_created(db, created)
        raise
    if created:
        await _announce_files(user_id, created)
    if not res.get("unchanged"):
        await store.announce(user_id, "update", wf, author="ai")
    await reporter.log(f"AI edit of {name}: {summary} (version {res['version']})", "ok")
    return {"ok": True, "file_id": int(file_id), "kind": kind, "name": name, "version": res["version"],
            "summary": summary, "ops": count, "unchanged": bool(res.get("unchanged")),
            "url": store.editor_url(kind, int(file_id)), "pictures": len(media)}


async def _announce_files(user_id: int | None, file_ids: list[int]) -> None:
    from app.services.realtime import sync

    async with get_sessionmaker()() as db:
        for fid in file_ids:
            wf = await db.get(store.WorkspaceFile, fid)
            if wf is not None:
                await sync(user_id, "file", "create", wf.id, {"id": wf.id, "path": wf.path, "name": wf.name})


# =========================================================================== FLUX background / picture
MAX_CANDIDATES = 4
#: office aspect -> media images service aspect / purpose (app/services/media/images.py ASPECTS, PURPOSES)
_MEDIA_ASPECT = {"16:9": "slide", "4:3": "landscape", "1:1": "square", "portrait": "portrait", "a4": "portrait",
                 "banner": "landscape"}


class _CandidateReporter:
    """The media service's progress for candidate ``index`` of ``count``, scaled into the job's 0..1 range."""

    def __init__(self, base: Any, index: int, count: int) -> None:
        self.base, self.index, self.count = base, index, count
        self.user_id, self.chat_id, self.job_id = base.user_id, base.chat_id, base.job_id

    async def step(self, message: str) -> None:
        await self.base.step(message)

    async def progress(self, value: float, message: str | None = None) -> None:
        await self.base.progress((self.index + max(0.0, min(1.0, value))) / self.count, message)

    async def log(self, message: str, level: str = "info") -> None:
        await self.base.log(message, level=level)

    def check_cancel(self) -> None:
        self.base.check_cancel()


async def paint_candidates(reporter: Reporter, *, prompt: str, aspect: str, purpose: str,
                           count: int) -> dict[str, Any]:
    """Paint ``count`` FLUX candidates one after another with the media images service (public render_images, one
    picture per call) and push each to the editor as soon as it is stored (``office.flux.candidate``)."""
    from app.services.media import common as media_common
    from app.services.media import images as media_images

    count = max(1, min(MAX_CANDIDATES, int(count)))
    base = media_common.Reporter(reporter.ctx, user_id=reporter.user_id, chat_id=reporter.chat_id,
                                 job_id=reporter.job_id, source="office")
    media_purpose = ("slide" if aspect in ("16:9", "banner") else "background") if purpose == "background" \
        else "document"
    label = "background" if purpose == "background" else "picture"
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    for index in range(count):
        await reporter.step(f"FLUX {label} candidate {index + 1}/{count}…")
        try:
            out = await media_images.render_images(
                prompt, reporter=_CandidateReporter(base, index, count), count=1,
                aspect=_MEDIA_ASPECT.get(aspect, "slide"), purpose=media_purpose,
                title=f"{label.capitalize()}: {prompt[:60]}", negative_prompt=flux.NEGATIVE,
                tags=["office", label], extra_meta={"office": purpose, "candidate": index + 1})
        except media_common.MediaUnavailable as exc:
            if candidates:  # keep what was painted
                errors.append(str(exc))
                break
            raise flux.FluxUnavailable(f"Image generation (FLUX) is unavailable: {exc}") from exc
        except (media_common.MediaInputError, media_common.MediaError) as exc:
            errors.append(str(exc))
            await reporter.warn(f"Candidate {index + 1} failed: {exc}")
            if len(errors) >= 2 and not candidates:
                break
            continue
        file_ids = list(out.get("file_ids") or [])
        if not file_ids:
            errors.append("no picture was stored")
            continue
        size = out.get("size") or [0, 0]
        item = {"index": index, "file_id": int(file_ids[0]), "url": store.media_url(int(file_ids[0])),
                "width": int(size[0] or 0), "height": int(size[1] or 0)}
        candidates.append(item)
        event = getattr(reporter.ctx, "event", None)
        if callable(event):
            await event("office.flux.candidate", {**item, "count": count, "prompt": prompt})
    if not candidates:
        raise OfficeJobError("FLUX could not paint the picture: " + ("; ".join(errors[:2]) or "unknown error"))
    first = candidates[0]
    await reporter.log(f"{len(candidates)} FLUX {label} candidate(s) ready - pick one", "ok")
    return {"ok": True, "candidates": candidates, "file_id": first["file_id"], "url": first["url"],
            "width": first["width"], "height": first["height"], "purpose": purpose, "prompt": prompt,
            "errors": errors}


async def make_background(reporter: Reporter, *, prompt: str, aspect: str = "16:9", purpose: str = "background",
                          user_id: int | None = None, project_id: int | None = None,
                          count: int | None = None) -> dict[str, Any]:
    prompt = " ".join(str(prompt or "").split())[:600]
    if len(prompt) < 3:
        raise OfficeJobError("Describe the picture you want.")
    purpose = purpose if purpose in ("background", "image") else "background"
    aspect = aspect if aspect in flux.ASPECTS else "16:9"
    if count is not None:
        return await paint_candidates(reporter, prompt=prompt, aspect=aspect, purpose=purpose, count=count)
    await reporter.step(f"Rendering a {purpose} with FLUX ({aspect})…")
    png = await flux.render(prompt, aspect=aspect, purpose=purpose)
    async with get_sessionmaker()() as db:
        wf = await flux.save(db, png, prompt, purpose=purpose, project_id=project_id)
        info = {"file_id": wf.id, "name": wf.name, "path": wf.path}
    from app.services.realtime import sync

    await sync(user_id, "file", "create", info["file_id"], {"id": info["file_id"], "path": info["path"],
                                                            "name": info["name"]})
    width, height = _png_size(png)
    await reporter.log(f"FLUX {purpose} saved as {info['path']}", "ok")
    return {"ok": True, **info, "url": store.media_url(info["file_id"]), "purpose": purpose, "width": width,
            "height": height, "prompt": prompt}


# =========================================================================== queue handlers
def _job_error(exc: store.OfficeError) -> Exception:
    """4xx-style refusals: no retry. Server-side hiccups (5xx, except "FLUX unavailable"): retryable."""
    if exc.status_code >= 500 and not isinstance(exc, flux.FluxUnavailable):
        return RuntimeError(exc.message)
    return OfficeJobError(exc.message)


@job_handler("office.create", lane="interactive", timeout_s=1500, max_attempts=2, title="Create office file")
async def office_create_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return await create_from_brief(
            Reporter(ctx), kind=str(payload.get("kind") or ""), title=payload.get("title") or "",
            brief=payload.get("brief") or "", theme=payload.get("theme"), images=bool(payload.get("images")),
            flux_backgrounds=bool(payload.get("flux_backgrounds")), rows=payload.get("rows"),
            slides=payload.get("slides"), project_id=payload.get("project_id"), user_id=ctx.user_id,
            chat_id=payload.get("chat_id") or ctx.chat_id, effort=str(payload.get("effort") or "medium"))
    except store.OfficeError as exc:
        raise _job_error(exc) from exc


@job_handler("office.edit", lane="interactive", timeout_s=900, max_attempts=1, title="AI edit of an office file")
async def office_edit_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return await edit_with_instruction(
            Reporter(ctx), file_id=int(payload.get("file_id") or 0), instruction=payload.get("instruction") or "",
            base_version=payload.get("base_version"), user_id=ctx.user_id,
            effort=str(payload.get("effort") or "medium"))
    except store.OfficeError as exc:
        raise _job_error(exc) from exc


@job_handler("office.background", lane="interactive", timeout_s=900, max_attempts=1, title="FLUX picture")
async def office_background_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        count = payload.get("count")
        return await make_background(Reporter(ctx), prompt=payload.get("prompt") or "",
                                     aspect=str(payload.get("aspect") or "16:9"),
                                     purpose=str(payload.get("purpose") or "background"), user_id=ctx.user_id,
                                     project_id=payload.get("project_id"),
                                     count=int(count) if isinstance(count, int) and not isinstance(count, bool)
                                     else None)
    except store.OfficeError as exc:
        raise _job_error(exc) from exc
