"""Password vault (/vault, Ctrl+Shift+P): zero-knowledge - the browser encrypts, the server stores ciphertext only.

* The master password never leaves the browser: WebCrypto PBKDF2-SHA256 (600,000 iterations, random 16-byte salt)
  derives a non-extractable AES-256-GCM key; every login (site, title, user name, password, notes) is encrypted with
  a fresh 12-byte IV before it is sent.
* The server stores ``vault_items.blob`` = ``{"v":1,"iv":<b64>,"ct":<b64>}`` and one ``kind="meta"`` row with the
  KDF parameters + an encrypted verifier. Anything that is not shaped like ciphertext is refused (400), including
  base64 that decodes to readable text - so plaintext can never be stored by mistake.
* No AI route, tool, memory or search can read the vault; there is no recovery without the master password.
* Changing the master password re-encrypts every item in the browser and replaces all rows in ONE transaction.
* Import (CSV from Chrome/Edge/Firefox/Bitwarden/1Password, or an Elvin backup) is parsed and encrypted in the
  browser; ``POST /api/vault/items/batch`` stores the ciphertexts all or nothing. The encrypted backup file is
  assembled in the browser from the ciphertext the server already has (still locked with the master password);
  ``POST /api/vault/restore`` turns such a backup into the vault when there is none (header + every entry, all or
  nothing). The plain-CSV export happens in the browser only, after the master password is typed again.
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from app.core.guards import page, page_args
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.system import VaultItem
from app.services.admin_auth import password_ok
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["vault"])
NAV = [{"label": "Passwords", "href": "/vault", "icon": "lock", "order": 30, "group": "System"}]

VAULT_MAX_ITEMS = 2000
VAULT_BLOB_MAX = 12000
RESET_PHRASE = "DELETE ALL PASSWORDS"
MIN_ITERATIONS = 100_000
MAX_ITERATIONS = 5_000_000


def _b64(value: Any, *, min_len: int, max_len: int, what: str) -> bytes:
    if not isinstance(value, str) or len(value) > max_len * 2:
        raise HTTPException(400, f"{what}: not base64")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(400, f"{what}: not base64") from exc
    if not min_len <= len(raw) <= max_len:
        raise HTTPException(400, f"{what}: wrong length")
    return raw


def _looks_like_plaintext(raw: bytes) -> bool:
    """AES-GCM output is uniformly random: >= 85% printable ASCII in 24+ bytes never happens by chance."""
    if len(raw) < 24:
        return False
    printable = sum(1 for b in raw if 32 <= b < 127 or b in (9, 10, 13))
    return printable / len(raw) >= 0.85


def _cipher(obj: Any, what: str) -> dict[str, Any]:
    if not isinstance(obj, dict) or set(obj) != {"iv", "ct"} | ({"v"} if "v" in obj else set()):
        raise HTTPException(400, f"{what}: only encrypted data is accepted ({{v, iv, ct}})")
    if obj.get("v", 1) != 1:
        raise HTTPException(400, f"{what}: unknown format version")
    _b64(obj["iv"], min_len=12, max_len=12, what=f"{what} iv")
    ct = _b64(obj["ct"], min_len=17, max_len=VAULT_BLOB_MAX, what=f"{what} ct")
    if _looks_like_plaintext(ct):
        raise HTTPException(400, f"{what}: this is not ciphertext - the vault only stores data encrypted in your "
                                 "browser")
    return {"v": 1, "iv": obj["iv"], "ct": obj["ct"]}


def validate_blob(blob: str) -> str:
    if not isinstance(blob, str) or len(blob) > VAULT_BLOB_MAX:
        raise HTTPException(400, "entry too large")
    try:
        obj = json.loads(blob)
    except ValueError as exc:
        raise HTTPException(400, "not an encrypted vault entry") from exc
    if not isinstance(obj, dict) or set(obj) != {"v", "iv", "ct"}:
        raise HTTPException(400, "not an encrypted vault entry - only {v, iv, ct} is accepted")
    return json.dumps(_cipher(obj, "entry"), separators=(",", ":"))


def validate_meta(meta: Any) -> str:
    if not isinstance(meta, dict) or set(meta) != {"v", "kdf", "iterations", "salt", "check"}:
        raise HTTPException(400, "vault header must be {v, kdf, iterations, salt, check}")
    if meta["v"] != 1 or meta["kdf"] != "PBKDF2-SHA256":
        raise HTTPException(400, "unsupported vault format")
    if not isinstance(meta["iterations"], int) or not MIN_ITERATIONS <= meta["iterations"] <= MAX_ITERATIONS:
        raise HTTPException(400, f"iterations must be {MIN_ITERATIONS:,}-{MAX_ITERATIONS:,}")
    _b64(meta["salt"], min_len=16, max_len=64, what="salt")
    check = _cipher(meta["check"], "verifier")
    return json.dumps({"v": 1, "kdf": "PBKDF2-SHA256", "iterations": meta["iterations"], "salt": meta["salt"],
                       "check": check}, separators=(",", ":"))


def _iso(dt: Any) -> str | None:
    if not dt:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()  # SQLite returns naive UTC


def item_dict(row: VaultItem) -> dict[str, Any]:
    return {"id": row.id, "blob": row.blob, "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at)}


async def _meta_row(db: Any) -> VaultItem | None:
    return (await db.execute(select(VaultItem).where(VaultItem.kind == "meta").order_by(VaultItem.id).limit(1))
            ).scalar_one_or_none()


@router.get("/vault", response_class=HTMLResponse, name="vault_page")
async def vault_page(user: CurrentUser) -> Response:
    return render("vault/index.html", {"title": "Password manager", "reset_phrase": RESET_PHRASE,
                                       "max_items": VAULT_MAX_ITEMS})


@router.get("/api/vault/meta")
async def api_meta(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _meta_row(db)
    count = int((await db.execute(select(func.count()).select_from(VaultItem).where(VaultItem.kind == "login")))
                .scalar_one())
    return {"exists": row is not None, "meta": json.loads(row.blob) if row else None, "count": count,
            "max_items": VAULT_MAX_ITEMS}


class MetaBody(BaseModel):
    meta: dict[str, Any]


@router.post("/api/vault/meta")
async def api_create_meta(body: MetaBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if await _meta_row(db) is not None:
        raise HTTPException(409, "The vault already exists - unlock it with your master password.")
    row = VaultItem(kind="meta", blob=validate_meta(body.meta))
    db.add(row)
    await db.commit()
    await sync(user.id, "vault", "create", None)
    return {"ok": True}


@router.get("/api/vault/items")
async def api_items(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 200) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=200, maximum=500)
    rows = (await db.execute(select(VaultItem).where(VaultItem.kind == "login").order_by(VaultItem.id)
                             .offset(off).limit(lim + 1))).scalars().all()
    return page([item_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


class ItemBody(BaseModel):
    blob: str = Field(min_length=10, max_length=VAULT_BLOB_MAX)


@router.post("/api/vault/items")
async def api_create_item(body: ItemBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    if await _meta_row(db) is None:
        raise HTTPException(409, "Create the vault (master password) first.")
    blob = validate_blob(body.blob)
    count = int((await db.execute(select(func.count()).select_from(VaultItem).where(VaultItem.kind == "login")))
                .scalar_one())
    if count >= VAULT_MAX_ITEMS:
        raise HTTPException(409, f"Limit reached: at most {VAULT_MAX_ITEMS} saved logins.")
    row = VaultItem(kind="login", blob=blob)
    db.add(row)
    await db.commit()
    await sync(user.id, "vault", "create", row.id)
    return item_dict(row)


class BatchBody(BaseModel):
    blobs: list[str] = Field(min_length=1, max_length=VAULT_MAX_ITEMS)


async def _login_count(db: Any) -> int:
    return int((await db.execute(select(func.count()).select_from(VaultItem).where(VaultItem.kind == "login")))
               .scalar_one())


@router.post("/api/vault/items/batch")
async def api_import_items(body: BatchBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Import: many entries encrypted in the browser, stored all or nothing (one bad entry -> nothing is stored)."""
    if await _meta_row(db) is None:
        raise HTTPException(409, "Create the vault (master password) first.")
    blobs = [validate_blob(b) for b in body.blobs]
    count = await _login_count(db)
    if count + len(blobs) > VAULT_MAX_ITEMS:
        raise HTTPException(409, f"Not imported: the vault holds at most {VAULT_MAX_ITEMS} logins (it has {count}, "
                                 f"the import adds {len(blobs)}). Nothing was changed.")
    rows = [VaultItem(kind="login", blob=b) for b in blobs]
    db.add_all(rows)
    await db.commit()
    await audit("vault.import", "logins imported", {"items": len(rows)},
                ip=request.client.host if request.client else None)
    await sync(user.id, "vault", "import", None, {"count": len(rows)})
    return {"ok": True, "count": len(rows), "ids": [r.id for r in rows]}


class RestoreBody(BaseModel):
    meta: dict[str, Any]
    blobs: list[str] = Field(default_factory=list, max_length=VAULT_MAX_ITEMS)


@router.post("/api/vault/restore")
async def api_restore(body: RestoreBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Restore an encrypted backup as THE vault (only when there is none): its header and every entry, all or
    nothing. The backup keeps the master password it was made with; the server only checks the ciphertext shape."""
    if await _meta_row(db) is not None:
        raise HTTPException(409, "A vault already exists here - unlock it and use Import to add the backup's logins "
                                 "to it. Nothing was changed.")
    meta = validate_meta(body.meta)
    blobs = [validate_blob(b) for b in body.blobs]
    db.add(VaultItem(kind="meta", blob=meta))
    db.add_all([VaultItem(kind="login", blob=b) for b in blobs])
    await db.commit()
    await audit("vault.restore", "vault restored from an encrypted backup", {"items": len(blobs)},
                ip=request.client.host if request.client else None)
    await sync(user.id, "vault", "create", None, {"restored": len(blobs)})
    return {"ok": True, "count": len(blobs)}


@router.put("/api/vault/items/{item_id}")
async def api_update_item(item_id: int, body: ItemBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(VaultItem, item_id)
    if row is None or row.kind != "login":
        raise HTTPException(404, "entry not found")
    row.blob = validate_blob(body.blob)
    await db.commit()
    await sync(user.id, "vault", "update", row.id)
    return item_dict(row)


@router.delete("/api/vault/items/{item_id}")
async def api_delete_item(item_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Called after the UI confirmation dialog."""
    row = await db.get(VaultItem, item_id)
    if row is None or row.kind != "login":
        raise HTTPException(404, "entry not found")
    await db.delete(row)
    await db.commit()
    await sync(user.id, "vault", "delete", item_id)
    return {"ok": True}


class RekeyItem(BaseModel):
    id: int
    blob: str = Field(min_length=10, max_length=VAULT_BLOB_MAX)


class RekeyBody(BaseModel):
    meta: dict[str, Any]
    items: list[RekeyItem] = Field(default_factory=list, max_length=VAULT_MAX_ITEMS)


@router.post("/api/vault/rekey")
async def api_rekey(body: RekeyBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Change the master password: a new header and EVERY item re-encrypted - all or nothing."""
    meta_row = await _meta_row(db)
    if meta_row is None:
        raise HTTPException(409, "There is no vault yet.")
    rows = {r.id: r for r in (await db.execute(select(VaultItem).where(VaultItem.kind == "login"))).scalars().all()}
    sent = {i.id for i in body.items}
    if sent != set(rows) or len(sent) != len(body.items):
        raise HTTPException(409, "The vault changed on another device - reload and try again. Nothing was changed.")
    new_meta = validate_meta(body.meta)
    blobs = {i.id: validate_blob(i.blob) for i in body.items}
    meta_row.blob = new_meta
    for item_id, blob in blobs.items():
        rows[item_id].blob = blob
    await db.commit()
    await audit("vault.rekey", "master password changed", {"items": len(blobs)},
                ip=request.client.host if request.client else None)
    await sync(user.id, "vault", "rekey", None)
    return {"ok": True, "items": len(blobs)}


class ResetBody(BaseModel):
    password: str = Field(default="", max_length=1024)
    confirm_text: str = Field(default="", max_length=60)


@router.post("/api/vault/reset")
async def api_reset(body: ResetBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Forgotten master password: the only way out is deleting every saved login (account password + phrase)."""
    if body.confirm_text.strip() != RESET_PHRASE:
        raise HTTPException(400, f"Type {RESET_PHRASE} to continue. Nothing was deleted.")
    if not await password_ok(db, user.id, body.password):
        raise HTTPException(403, "Wrong account password - nothing was deleted.")
    result = await db.execute(delete(VaultItem))
    await db.commit()
    await audit("vault.reset", "all saved logins deleted", {"rows": int(result.rowcount or 0)},
                ip=request.client.host if request.client else None)
    await sync(user.id, "vault", "reset", None)
    return {"ok": True}
