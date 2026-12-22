#!/usr/bin/env python3
"""A small client for Elvin Ace's external API (docs/API.md). Standard library only.

    set ELVIN_API_KEY=elv_...            (or export it)
    python scripts/elvin_api_client.py ask "What is the capital of France?"
    python scripts/elvin_api_client.py send "Check these, please" --file a.pdf --file b.png
    python scripts/elvin_api_client.py follow
    python scripts/elvin_api_client.py details --context 8

Files are sent with their SHA-256 and checked against the server's after a download."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode


class ApiError(Exception):
    """``{"error": {"code", "message", "details"}}`` of a refused or failed call."""

    def __init__(self, status: int, body: dict[str, Any], retry_after: str | None = None) -> None:
        error = body.get("error") or {}
        self.status, self.code = status, str(error.get("code") or "error")
        self.details: dict[str, Any] = error.get("details") or {}
        self.retry_after = int(retry_after) if (retry_after or "").isdigit() else None
        super().__init__(f"{status} {self.code}: {error.get('message') or 'no details'}")


class Elvin:
    """``chat=None`` is the key's own (or bound) chat."""

    def __init__(self, url: str, key: str, *, timeout: float = 180) -> None:
        self.base, self.key, self.timeout = url.rstrip("/") + "/api/ext/v1", key, timeout

    def call(self, method: str, path: str, *, body: bytes | None = None, content_type: str = "",
             headers: dict[str, str] | None = None) -> tuple[bytes, dict[str, str]]:
        request = urllib.request.Request(self.base + path, data=body, method=method, headers={  # noqa: S310 - the
            # address is the caller's own Elvin Ace
            "Authorization": f"Bearer {self.key}", "Accept": "application/json",
            **({"Content-Type": content_type} if content_type else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as answer:  # noqa: S310 - see above
                return answer.read(), {k.lower(): v for k, v in answer.headers.items()}
        except urllib.error.HTTPError as exc:
            data = exc.read()
            with contextlib.suppress(ValueError):
                raise ApiError(exc.code, json.loads(data), exc.headers.get("Retry-After")) from None
            raise ApiError(exc.code, {"error": {"message": data[:200].decode("utf-8", "replace")}}) from None

    def json(self, method: str, path: str, data: dict[str, Any] | None = None, **headers: str) -> dict[str, Any]:
        body = json.dumps(data).encode() if data is not None else None
        raw, _ = self.call(method, path, body=body, content_type="application/json" if data is not None else "",
                           headers=headers)
        return json.loads(raw)

    def me(self) -> dict[str, Any]:
        return self.json("GET", "/me")

    def chats(self) -> list[dict[str, Any]]:
        return self.json("GET", "/chats?limit=100")["chats"]

    def start_chat(self, title: str = "") -> dict[str, Any]:
        return self.json("POST", "/chats", {"title": title})

    def details(self, chat: int | None = None, context: int = 3) -> dict[str, Any]:
        return self.json("GET", f"/chats/{chat or self.chats()[-1]['id']}/details?{urlencode({'context': context})}")

    # -------------------------------------------------------------------------------- messages and files
    def send(self, text: str = "", *, files: Iterable[str | Path] = (), file_ids: Iterable[int] = (),
             chat: int | None = None, wait: float = 60, repeat_key: str | None = None) -> dict[str, Any]:
        """Send a message and wait for its reply: ``answer["reply"]`` (None while it is still being written)."""
        path = f"/chats/{chat}/messages" if chat else "/messages"
        paths, ids = [Path(f) for f in files], list(file_ids)
        once = {"Idempotency-Key": repeat_key or uuid.uuid4().hex}  # a repeat never sends the message twice
        if not paths:
            answer = self.json("POST", path, {"text": text, "file_ids": ids, "wait": min(wait, 60)}, **once)
        else:
            fields = [("text", text), ("wait", str(min(wait, 60))), *(("file_ids", str(i)) for i in ids)]
            body, kind = multipart(fields, paths)
            answer = json.loads(self.call("POST", path, body=body, content_type=kind, headers=once)[0])
        end = time.monotonic() + wait
        while answer["status"] == "pending" and (left := end - time.monotonic()) > 0:
            answer = self.json("GET", f"/messages/{answer['message_id']}?{urlencode({'wait': min(30, max(1, left))})}")
        return answer

    def upload(self, files: Iterable[str | Path]) -> list[dict[str, Any]]:
        body, kind = multipart([], [Path(f) for f in files])
        return json.loads(self.call("POST", "/files", body=body, content_type=kind)[0])["files"]

    def download(self, file_id: int, folder: str | Path = ".") -> Path:
        """Save a file and check it against the server's SHA-256."""
        info = self.json("GET", f"/files/{int(file_id)}/info")
        data, headers = self.call("GET", f"/files/{int(file_id)}")
        if not hashlib.sha256(data).hexdigest() == headers.get("x-checksum-sha256") == info["sha256"]:
            raise ValueError(f"{info['name']} was damaged on the way: its checksum does not match")
        name = Path(str(info["name"]).replace("\\", "/")).name or f"file-{file_id}"  # never a path from outside
        target = Path(folder) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def messages(self, chat: int | None = None, since_id: int = 0, wait: float = 0) -> dict[str, Any]:
        chat = chat or self.chats()[-1]["id"]
        return self.json("GET", f"/chats/{chat}/messages?{urlencode({'since_id': since_id, 'wait': wait})}")

    def follow(self, chat: int | None = None, since_id: int = 0) -> Iterator[dict[str, Any]]:
        """New messages as they arrive: your app's, the owner's and the AI's."""
        chat = chat or self.chats()[-1]["id"]
        while True:
            try:
                got = self.messages(chat, since_id, wait=30)
            except ApiError as exc:
                if exc.status not in (429, 503):
                    raise
                time.sleep(exc.retry_after or 5)
                continue
            yield from got["messages"]
            since_id = got["last_id"]
            if got["pending"]:
                time.sleep(1)  # a reply is still being written


def multipart(fields: list[tuple[str, str]], files: list[Path]) -> tuple[bytes, str]:
    """A multipart body with each file and its checksum, in the same order."""
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for path in files:
        data = path.read_bytes()
        name = path.name.replace('"', "%22").replace("\r", "").replace("\n", "")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="sha256"\r\n\r\n'
                     f"{hashlib.sha256(data).hexdigest()}\r\n".encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                     f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def show(message: dict[str, Any]) -> None:
    who = {"client": "app", "admin": "owner", "assistant": "Elvin"}.get(message["author"], message["author"])
    print(f"[{message['id']}] {who}: {message['text']}")
    for item in message.get("files") or []:
        print(f"      file {item['id']}: {item['name']} ({item['type']}, {item['size']} bytes)")
    for error in message.get("errors") or []:
        print(f"      not permitted: {error['message']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Talk to Elvin Ace through its external API (docs/API.md).")
    parser.add_argument("--url", default=os.environ.get("ELVIN_URL", "http://127.0.0.1:8777"))
    parser.add_argument("--chat", type=int, help="chat id (default: the key's own chat)")
    sub = parser.add_subparsers(dest="do", required=True)
    for name in ("ask", "send"):
        part = sub.add_parser(name, help="send a message and print the reply")
        part.add_argument("text")
        part.add_argument("--file", action="append", default=[], help="a file to send with it (repeat for more)")
        part.add_argument("--wait", type=float, default=120)
    sub.add_parser("me", help="what this key may do")
    sub.add_parser("chats", help="the key's chats")
    sub.add_parser("follow", help="print new messages as they arrive (Ctrl+C ends it)")
    part = sub.add_parser("download", help="save a file")
    part.add_argument("file_id", type=int)
    part.add_argument("--to", default=".")
    part = sub.add_parser("details", help="what was asked in the chat, and a summary")
    part.add_argument("--context", type=int, default=3, choices=range(1, 11), metavar="1-10")
    args = parser.parse_args()
    key = os.environ.get("ELVIN_API_KEY", "").strip()
    if not key:
        print("Set the environment variable ELVIN_API_KEY to your API key first.", file=sys.stderr)
        return 2
    elvin = Elvin(args.url, key)
    try:
        if args.do in ("ask", "send"):
            answer = elvin.send(args.text, files=args.file, chat=args.chat, wait=args.wait)
            if answer["reply"] is None:
                print(f"Still being written - see message {answer['message_id']} later.")
            else:
                show(answer["reply"])
        elif args.do in ("me", "chats"):
            print(json.dumps(elvin.me() if args.do == "me" else elvin.chats(), indent=2, ensure_ascii=False))
        elif args.do == "download":
            print(elvin.download(args.file_id, args.to))
        elif args.do == "details":
            print(json.dumps(elvin.details(args.chat, args.context), indent=2, ensure_ascii=False))
        else:
            for message in elvin.follow(args.chat):
                show(message)
    except KeyboardInterrupt:
        return 0
    except (ApiError, ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
