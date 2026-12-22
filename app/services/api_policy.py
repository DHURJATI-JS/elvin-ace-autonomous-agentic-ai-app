"""Policies of API keys for the external API (``/api/ext/v1``) and the chats a key owns.

A policy says what the app behind a key may send and receive (payload types), whether it is bound to one chat, what
its AI may run (``exec_permission``), which of the user's own memories and other private data it may read, its rate
limits, the IP addresses it may come from and when it expires. It also governs the key's chats themselves
(app/services/api_scope.py), whoever writes in them.

Creating a key creates its chat. The chats of a key cannot be deleted while the key is active
(:func:`protecting_key`); they can be once it is revoked. They stay limited by the policy as long as they exist.
"""

from __future__ import annotations

import ipaddress
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS, LimitExceeded
from app.models.api_models import ApiChat, ApiKeyPolicy, ApiMemory, ApiTurn
from app.models.chat import Chat
from app.models.memory import MEMORY_KINDS
from app.models.system import ApiKey
from app.services import workspace as ws

logger = logging.getLogger(__name__)

#: payload type -> label. "text" is the message text itself; every file is one of the others.
PAYLOAD_TYPES: dict[str, str] = {
    "text": "Text messages", "images": "Images", "documents": "Documents & PDF", "spreadsheets": "Spreadsheets",
    "presentations": "Presentations", "audio": "Audio", "video": "Video", "archives": "Archives",
    "code": "Code & text files", "other": "Other files",
}
_CATEGORY_TYPE = {"images": "images", "documents": "documents", "pdfs": "documents", "spreadsheets": "spreadsheets",
                  "presentations": "presentations", "music": "audio", "videos": "video", "archives": "archives",
                  "code": "code", "text": "code"}
EXEC_PERMISSIONS: dict[str, str] = {
    "none": "chat only, no tools", "read": "read-only tools", "actions": "actions (risky ones ask you first)",
}
#: Private data besides memory that tools may touch, per area (app/services/api_scope.py says which tool needs what).
AREAS: dict[str, str] = {
    "files": "Files outside the chat", "notes": "Notes, to-dos & reminders", "contacts": "Contacts",
    "mail": "E-mail & messages", "devices": "Devices & this PC", "browser": "Browser (tabs, pages, history)",
    "knowledge": "Learned knowledge", "code": "Code projects & GitHub", "media": "Music, pictures & characters",
    "tables": "Your data tables", "other": "Everything else",
}
#: Categories of the user's own memory a key may read; "standing" = the lasting instructions given to Elvin.
MEMORY_CHOICES: dict[str, str] = {**MEMORY_KINDS, "standing": "Standing instructions"}
#: What a key gets when nobody chose anything (also every key made before policies existed): the least.
DEFAULTS: dict[str, Any] = {"send_types": ["text"], "receive_types": ["text"], "bound": False, "bound_chat_id": None,
                            "exec_permission": "none", "memory_kinds": [], "data_areas": [], "per_minute": None,
                            "per_day": None, "max_concurrent": None, "ip_allowlist": [], "expires_at": None}
MAX_ALLOWED_IPS = 50


class PolicyError(ValueError):
    """A policy value that cannot be used; the message is for the admin."""


def payload_type(name: str) -> str:
    """The payload type of a file, from its name (its content is checked against the name separately)."""
    return _CATEGORY_TYPE.get(ws.category_for(name), "other")


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def clean_network(entry: str) -> str:
    """One allow-list entry: an address ("203.0.113.7") or a network ("203.0.113.0/24"), normalised."""
    raw = str(entry or "").strip()
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise PolicyError(f"“{raw[:60]}” is not an IP address or network (like 203.0.113.7 or 203.0.113.0/24).") \
            from exc
    if isinstance(net, ipaddress.IPv6Network) and net.prefixlen >= 96 and net.network_address.ipv4_mapped:
        net = ipaddress.ip_network(f"{net.network_address.ipv4_mapped}/{net.prefixlen - 96}", strict=False)
    return str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)


def ip_allowed(ip: str, allowlist: list[str] | None) -> bool:
    if not allowlist:
        return True
    from app.core.guards import norm_ip

    try:
        address = ipaddress.ip_address(norm_ip(ip))
    except ValueError:
        return False
    for entry in allowlist:
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except (ValueError, TypeError):
            continue
    return False


def _choices(value: Any, allowed: dict[str, str], what: str) -> list[str]:
    items = list(dict.fromkeys(str(v) for v in value or []))
    bad = [v for v in items if v not in allowed]
    if bad:
        raise PolicyError(f"Unknown {what}: {', '.join(bad[:5])}. Choose from: {', '.join(allowed)}.")
    return items


def _number(value: Any, what: str, maximum: int) -> int | None:
    if value is None or value == "":
        return None
    number = int(value)
    if not 1 <= number <= maximum:
        raise PolicyError(f"{what} must be between 1 and {maximum:,} (empty = the default).")
    return number


def clean(values: dict[str, Any]) -> dict[str, Any]:
    """Validate the policy fields in ``values`` (only those given)."""
    out: dict[str, Any] = {}
    if "send_types" in values:
        out["send_types"] = _choices(values["send_types"], PAYLOAD_TYPES, "payload type to send")
    if "receive_types" in values:
        out["receive_types"] = _choices(values["receive_types"], PAYLOAD_TYPES, "payload type to receive")
    for side in ("send_types", "receive_types"):
        if side in out and not out[side]:
            raise PolicyError("Allow at least one payload type in each direction.")
    if "exec_permission" in values:
        if values["exec_permission"] not in EXEC_PERMISSIONS:
            raise PolicyError(f"The tool permission is one of: {', '.join(EXEC_PERMISSIONS)}.")
        out["exec_permission"] = values["exec_permission"]
    if "memory_kinds" in values:
        out["memory_kinds"] = _choices(values["memory_kinds"], MEMORY_CHOICES, "memory category")
    if "data_areas" in values:
        out["data_areas"] = _choices(values["data_areas"], AREAS, "data area")
    if "per_minute" in values:
        out["per_minute"] = _number(values["per_minute"], "Requests per minute", 10_000)
    if "per_day" in values:
        out["per_day"] = _number(values["per_day"], "Requests per day", 10_000_000)
    if "max_concurrent" in values:
        out["max_concurrent"] = _number(values["max_concurrent"], "Requests in progress at once", 100)
    if "ip_allowlist" in values:
        entries = [e for e in (str(v).strip() for v in values["ip_allowlist"] or []) if e]
        if len(entries) > MAX_ALLOWED_IPS:
            raise PolicyError(f"At most {MAX_ALLOWED_IPS} IP addresses or networks.")
        out["ip_allowlist"] = list(dict.fromkeys(clean_network(e) for e in entries))
    if "expires_at" in values:
        expires = values["expires_at"]
        if isinstance(expires, str):
            try:
                expires = datetime.fromisoformat(expires)
            except ValueError as exc:
                raise PolicyError("The expiry must be an ISO date and time.") from exc
        expires = aware(expires)
        if expires is not None and expires <= datetime.now(UTC):
            raise PolicyError("The expiry is in the past - choose a later time, or leave it empty.")
        out["expires_at"] = expires
    if "bound" in values:
        out["bound"] = bool(values["bound"])
    if "bound_chat_id" in values:
        out["bound_chat_id"] = int(values["bound_chat_id"]) if values["bound_chat_id"] else None
    return out


# ------------------------------------------------------------------------------------------------ reading and creating
async def load(db: AsyncSession, key_id: int) -> ApiKeyPolicy | None:
    return await db.get(ApiKeyPolicy, key_id)


async def chats_of(db: AsyncSession, key_id: int) -> list[ApiChat]:
    return list((await db.execute(select(ApiChat).where(ApiChat.key_id == key_id)
                                  .order_by(ApiChat.main.desc(), ApiChat.chat_id))).scalars())


async def start_chat(db: AsyncSession, key: ApiKey, title: str = "", *, main: bool = False) -> Chat:
    """A new chat of ``key`` (flushed, not committed): it is created and marked as the key's in one transaction, so it
    is never, not even for a moment, an ordinary chat with the user's full access."""
    from app.services import api_scope
    from app.services.chat_service import create_chat

    owned = int((await db.execute(select(func.count()).select_from(ApiChat)
                                  .where(ApiChat.key_id == key.id))).scalar_one())
    if not main and owned >= LIMITS["api_chats_per_key"]:
        raise LimitExceeded("api_chats_per_key", LIMITS["api_chats_per_key"], "chats of this API key")
    chat = await create_chat(db, title=" ".join((title or key.name).split())[:200] or key.name)
    db.add(ApiChat(chat_id=chat.id, key_id=key.id, key_name=key.name[:80], main=main))
    await db.flush()
    api_scope.forget_chat(chat.id)
    return chat


async def ensure(db: AsyncSession, key: ApiKey, values: dict[str, Any] | None = None) -> ApiKeyPolicy:
    """The key's policy, made with ``values`` (else the defaults) when it has none yet, together with its chat."""
    policy = await db.get(ApiKeyPolicy, key.id)
    if policy is None:
        fields = {**DEFAULTS, **clean(values or {})}
        fields["bound_chat_id"] = None
        policy = ApiKeyPolicy(key_id=key.id, chosen=values is not None, **fields)
        db.add(policy)
        await db.flush()
    chats = await chats_of(db, key.id)
    if not chats and not key.revoked:
        chat = await start_chat(db, key, main=True)
        chats = await chats_of(db, key.id)
        if policy.bound:
            policy.bound_chat_id = chat.id
    if policy.bound and policy.bound_chat_id is None and chats:
        policy.bound_chat_id = chats[0].chat_id
    await db.flush()
    return policy


async def update(db: AsyncSession, key: ApiKey, values: dict[str, Any]) -> ApiKeyPolicy:
    policy = await ensure(db, key)
    changes = clean(values)
    if changes.get("bound_chat_id") is not None:
        owned = {c.chat_id for c in await chats_of(db, key.id)}
        if changes["bound_chat_id"] not in owned:
            raise PolicyError("A key can only be bound to one of its own chats.")
    for name, value in changes.items():
        setattr(policy, name, value)
    policy.chosen = True
    if policy.bound and policy.bound_chat_id is None:
        chats = await chats_of(db, key.id)
        policy.bound_chat_id = chats[0].chat_id if chats else None
    await db.flush()
    return policy


def limit_of(policy: ApiKeyPolicy | None, name: str) -> int:
    """per_minute / per_day / max_concurrent: the key's own value, else the default (LIMIT_API_KEY_* in .env)."""
    own = getattr(policy, name, None) if policy is not None else None
    return int(own or LIMITS[f"api_key_{name}"])


def describe(policy: ApiKeyPolicy | None) -> str:
    """One line for the chat header: "no global memory, read-only tools"."""
    if policy is None:
        return "nothing permitted (the key was removed)"
    memory = "no global memory" if not policy.memory_kinds else \
        "global memory: " + ", ".join(MEMORY_CHOICES.get(k, k) for k in policy.memory_kinds[:4]) \
        + (f" and {len(policy.memory_kinds) - 4} more" if len(policy.memory_kinds) > 4 else "") + " (read only)"
    parts = [memory, EXEC_PERMISSIONS.get(policy.exec_permission, "chat only, no tools")]
    if policy.data_areas:
        parts.append("may use: " + ", ".join(AREAS.get(a, a) for a in policy.data_areas[:4])
                     + ("…" if len(policy.data_areas) > 4 else ""))
    return ", ".join(parts)


def policy_dict(policy: ApiKeyPolicy | None) -> dict[str, Any]:
    if policy is None:
        return {**DEFAULTS, "limits": {}, "text": describe(None)}
    return {
        "send_types": list(policy.send_types or []), "receive_types": list(policy.receive_types or []),
        "bound": policy.bound, "bound_chat_id": policy.bound_chat_id, "exec_permission": policy.exec_permission,
        "memory_kinds": list(policy.memory_kinds or []), "data_areas": list(policy.data_areas or []),
        "per_minute": policy.per_minute, "per_day": policy.per_day, "max_concurrent": policy.max_concurrent,
        "limits": {n: limit_of(policy, n) for n in ("per_minute", "per_day", "max_concurrent")},
        "ip_allowlist": list(policy.ip_allowlist or []), "expires_at": iso(policy.expires_at),
        "text": describe(policy), "chosen": policy.chosen,
    }


# ------------------------------------------------------------------------------------------------ the key's chats
async def protecting_key(db: AsyncSession, chat_id: int) -> str | None:
    """The name of the active key this chat belongs to: while it is active, the chat cannot be deleted."""
    row = (await db.execute(select(ApiKey.name).join(ApiChat, ApiChat.key_id == ApiKey.id)
                            .where(ApiChat.chat_id == chat_id, ApiKey.revoked.is_(False)))).first()
    return str(row[0]) if row is not None else None


async def protected_chats(db: AsyncSession, chat_ids: list[int] | None = None) -> set[int]:
    """The chats (of ``chat_ids``, or all) that belong to active keys."""
    stmt = select(ApiChat.chat_id).join(ApiKey, ApiKey.id == ApiChat.key_id).where(ApiKey.revoked.is_(False))
    if chat_ids is not None:
        stmt = stmt.where(ApiChat.chat_id.in_(chat_ids))
    return {int(c) for c in (await db.execute(stmt)).scalars()}


async def chat_deleted(db: AsyncSession, chat_id: int) -> None:
    """Forget what belonged to a deleted chat: its mark, its turns and the memories taken from it."""
    from app.services import api_scope

    await db.execute(delete(ApiChat).where(ApiChat.chat_id == chat_id))
    await db.execute(delete(ApiTurn).where(ApiTurn.chat_id == chat_id))
    await db.execute(delete(ApiMemory).where(ApiMemory.source_chat_id == chat_id))
    api_scope.forget_chat(chat_id)


async def forget_key(db: AsyncSession, key_id: int) -> None:
    """A revoked key is removed from the list: its policy, turns and memories go. Its chats stay (the user deletes
    them when they want to) and stay without any permission, because their key is gone."""
    await db.execute(delete(ApiKeyPolicy).where(ApiKeyPolicy.key_id == key_id))
    await db.execute(delete(ApiTurn).where(ApiTurn.key_id == key_id))
    await db.execute(delete(ApiMemory).where(ApiMemory.key_id == key_id))


async def annotate(db: AsyncSession, items: list[dict[str, Any]], *, id_of: str = "id") -> list[dict[str, Any]]:
    """Add ``api`` to the chats (as dicts) that belong to a key: the badge and the policy line of the chat page."""
    ids = [int(i[id_of]) for i in items if i.get(id_of)]
    if not ids:
        return items
    rows = (await db.execute(select(ApiChat, ApiKey, ApiKeyPolicy)
                             .outerjoin(ApiKey, ApiKey.id == ApiChat.key_id)
                             .outerjoin(ApiKeyPolicy, ApiKeyPolicy.key_id == ApiChat.key_id)
                             .where(ApiChat.chat_id.in_(ids)))).all()
    found = {mark.chat_id: (mark, key, policy) for mark, key, policy in rows}
    for item in items:
        entry = found.get(item.get(id_of))
        if entry is None:
            continue
        mark, key, policy = entry
        item["api"] = {"key_id": mark.key_id, "name": key.name if key is not None else mark.key_name,
                       "active": key is not None and not key.revoked, "removed": key is None,
                       "policy": describe(policy if key is not None else None),
                       "deletable": key is None or key.revoked}
    return items
