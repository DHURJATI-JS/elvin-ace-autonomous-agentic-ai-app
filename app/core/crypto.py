"""AES-256-GCM encryption at rest for sensitive database columns and blobs.

* Key: ``DATA_ENCRYPTION_KEY`` in ``.env`` (base64 of 32 random bytes, made by scripts/init_env.py).
  A per-purpose key is derived with HKDF-SHA256, so the same master key never encrypts two kinds of data
  with the same derived key.
* Every value gets a fresh 96-bit random nonce. Stored text format: ``enc1:<base64(nonce|ciphertext|tag)>``.
* The column name is bound as associated data (AAD): a ciphertext copied into another column does not decrypt.
* Values without the ``enc1:`` prefix are returned unchanged (rows written before encryption was enabled),
  so turning encryption on never breaks old data.
* SQL can never compare or sort encrypted values (a fresh nonce makes every ciphertext different): a query such as
  ``where(Chat.title == "x")`` silently matches nothing. Such comparisons raise in tests and log an error otherwise;
  match those columns in Python (``IS NULL`` / ``== None`` checks stay allowed).

Use in models::

    from app.core.crypto import EncryptedText, EncryptedJSON
    body: Mapped[str] = mapped_column(EncryptedText("notes.body"))
"""

from __future__ import annotations

import base64
import json
import logging
import os
from functools import lru_cache
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import Text
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BindParameter, ClauseElement
from sqlalchemy.types import TypeDecorator

from app.core.config import get_settings

logger = logging.getLogger(__name__)

PREFIX = "enc1:"
BLOB_MAGIC = b"ELV1"
_NONCE = 12


class CryptoError(RuntimeError):
    """Decryption failed (wrong key, tampered value) or no key is configured."""


@lru_cache(maxsize=1)
def _master_key() -> bytes:
    raw = get_settings().DATA_ENCRYPTION_KEY
    value = raw.get_secret_value() if raw else os.environ.get("DATA_ENCRYPTION_KEY", "")
    if not value:
        settings = get_settings()
        if settings.is_production:
            raise CryptoError("DATA_ENCRYPTION_KEY is not set")
        # Development/tests without a key: derive one from SECRET_KEY so data stays readable across restarts
        # when SECRET_KEY is fixed. Logged once.
        logger.warning("DATA_ENCRYPTION_KEY is not set: deriving the data key from SECRET_KEY")
        value = base64.b64encode(settings.secret_key.encode("utf-8")[:32].ljust(32, b"0")).decode()
    try:
        key = base64.b64decode(value)
    except ValueError as exc:  # pragma: no cover - configuration error
        raise CryptoError("DATA_ENCRYPTION_KEY must be base64") from exc
    if len(key) != 32:
        raise CryptoError("DATA_ENCRYPTION_KEY must decode to 32 bytes")
    return key


@lru_cache(maxsize=64)
def _derived(purpose: str) -> AESGCM:
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"elvin-ace/v1", info=purpose.encode("utf-8"))
    return AESGCM(hkdf.derive(_master_key()))


def reset_keys() -> None:
    """Forget cached keys (tests that change the key)."""
    _master_key.cache_clear()
    _derived.cache_clear()


def encrypt_bytes(data: bytes, purpose: str = "blob") -> bytes:
    nonce = os.urandom(_NONCE)
    return BLOB_MAGIC + nonce + _derived(purpose).encrypt(nonce, data, purpose.encode("utf-8"))


def decrypt_bytes(data: bytes, purpose: str = "blob") -> bytes:
    if not data.startswith(BLOB_MAGIC):
        return data  # stored before encryption was switched on
    body = data[len(BLOB_MAGIC):]
    try:
        return _derived(purpose).decrypt(body[:_NONCE], body[_NONCE:], purpose.encode("utf-8"))
    except Exception as exc:  # cryptography raises InvalidTag
        raise CryptoError(f"could not decrypt blob ({purpose})") from exc


def encrypt_text(value: str, purpose: str) -> str:
    nonce = os.urandom(_NONCE)
    sealed = _derived("text").encrypt(nonce, value.encode("utf-8"), purpose.encode("utf-8"))
    return PREFIX + base64.b64encode(nonce + sealed).decode("ascii")


def decrypt_text(value: str, purpose: str) -> str:
    if not value.startswith(PREFIX):
        return value
    raw = base64.b64decode(value[len(PREFIX):])
    try:
        return _derived("text").decrypt(raw[:_NONCE], raw[_NONCE:], purpose.encode("utf-8")).decode("utf-8")
    except Exception as exc:
        raise CryptoError(f"could not decrypt value ({purpose})") from exc


_NULL_CHECKS = (operators.is_, operators.is_not)


class EncryptedValueComparisonError(RuntimeError):
    """A SQL comparison/sort on an encrypted column: it can never match (see the module docstring)."""


def _is_value(operand: Any) -> bool:
    """A Python value or bound parameter (``col == "x"``), not another column (SQLAlchemy compares columns with ``==``
    internally, e.g. as dictionary keys during bulk updates)."""
    return not isinstance(operand, ClauseElement) or isinstance(operand, BindParameter)


class _EncryptedComparator(TypeDecorator.Comparator):
    """Comparing an encrypted column with a value, LIKE/IN or sorting by it is a bug to surface (NULL is fine)."""

    def operate(self, op: Any, *other: Any, **kwargs: Any) -> Any:
        null_check = op in _NULL_CHECKS or (op in (operators.eq, operators.ne) and other and other[0] is None)
        if not null_check and (not other or any(_is_value(o) for o in other)):
            message = (f"SQL {getattr(op, '__name__', op)} on the encrypted column {self.expr} never matches: "
                       "compare it in Python instead")
            if get_settings().is_test:
                raise EncryptedValueComparisonError(message)
            logger.error(message)
        return super().operate(op, *other, **kwargs)


class EncryptedText(TypeDecorator):
    """A TEXT column whose value is AES-GCM encrypted in the database. ``purpose`` = "table.column"."""

    impl = Text
    cache_ok = True
    comparator_factory = _EncryptedComparator

    def __init__(self, purpose: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.purpose = purpose

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        return encrypt_text(str(value), self.purpose)

    def process_result_value(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        try:
            return decrypt_text(value, self.purpose)
        except CryptoError:
            logger.error("undecryptable value in %s (wrong DATA_ENCRYPTION_KEY?)", self.purpose)
            return "[encrypted - key mismatch]"


class EncryptedJSON(TypeDecorator):
    """JSON stored as encrypted text."""

    impl = Text
    cache_ok = True
    comparator_factory = _EncryptedComparator

    def __init__(self, purpose: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.purpose = purpose

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        return encrypt_text(json.dumps(value, ensure_ascii=False, default=str), self.purpose)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None
        try:
            return json.loads(decrypt_text(value, self.purpose))
        except (CryptoError, ValueError):
            logger.error("undecryptable JSON in %s", self.purpose)
            return None
