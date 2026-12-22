"""How the coding model hands over a change: plain file blocks, read line by line.

It used to be one JSON object with every file as a string. In the training (2026-12-20) the same fix was thrown away
four times, after 27 minutes of writing, because one quote in a Python file was not escaped. In blocks nothing is
escaped, a file that is complete stays complete whatever comes after it, and an answer that was cut off at the length
limit goes on where it stopped::

    <file path="src/app.py">
    ...the complete new content...
    </file>
    <delete path="old.py"/>
    <run>python -m pytest -q</run>
    <done/>

A model that still answers with the JSON object is understood as well."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import regex as re

__all__ = ["FORMAT", "MAX_PARTS", "Part", "ask", "parse"]

FORMAT = """<file path="relative/path">
the COMPLETE new content of this file, exactly as it must be on disk
</file>
<delete path="relative/path"/>
<run>a shell command that tests the change, for example python -m pytest -q</run>
<done/>"""
#: Requests for one change: the answer, and how often it may go on after it was cut off
MAX_PARTS = 6
TAIL_LINES = 12  # of a file that was cut off: shown to the model, so that it goes on with the very next line

_OPEN = re.compile(r"^\s*<file\s+path\s*=\s*[\"']?(?P<path>[^\"'<>\n]{1,300}?)[\"']?\s*>(?P<rest>.*)$", re.I)
_CLOSE = re.compile(r"^\s*</file>\s*$", re.I)
_CLOSE_AT_END = re.compile(r"</file>\s*$", re.I)
_DELETE = re.compile(r"^\s*<delete\s+path\s*=\s*[\"']?(?P<path>[^\"'<>\n]{1,300}?)[\"']?\s*/?>(?:\s*</delete>)?\s*$",
                     re.I)
_RUN = re.compile(r"<run>\s*(?P<command>.*?)\s*</run>", re.I | re.S)
_DONE = re.compile(r"^\s*<done\s*/?>(?:\s*</done>)?\s*$", re.I)
#: "Here is the rest of the file:" before the file goes on
_CHATTER = re.compile(r"^\s*(?:ok(?:ay)?|sure|here(?:['’]?s|\s+is|\s+are)?|continuing|the\s+(?:rest|next))\b"
                      r"[^\n]{0,120}:\s*$", re.I)


@dataclass
class Part:
    """What one answer holds. ``open_path``: the file it was cut off in, with the complete lines so far."""

    files: dict[str, str] = field(default_factory=dict)
    deletes: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    done: bool = False
    open_path: str = ""
    open_text: str = ""
    notes: str = ""
    json: bool = False

    def empty(self) -> bool:
        return not (self.files or self.deletes or self.commands or self.done or self.open_path)


def _content(lines: list[str]) -> str:
    """The lines of a file block, without a Markdown fence somebody put around the whole file."""
    body = list(lines)
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if len(body) >= 2 and re.fullmatch(r"\s*(?:`{3,}|~{3,})[\w.+-]*\s*", body[0]) \
            and re.fullmatch(r"\s*(?:`{3,}|~{3,})\s*", body[-1]):
        body = body[1:-1]
    return "\n".join(body) + "\n" if body else ""


def _joined(before: str, more: list[str]) -> str:
    """A file that goes on in the next answer. The model often repeats the last lines it had written: once is enough."""
    had = before.split("\n")[:-1] if before.endswith("\n") else before.split("\n")
    if more and re.fullmatch(r"\s*(?:`{3,}|~{3,})[\w.+-]*\s*", more[0]):
        more = more[1:]
        if more and re.fullmatch(r"\s*(?:`{3,}|~{3,})\s*", more[-1]):
            more = more[:-1]
    for k in range(min(len(had), len(more), 60), 0, -1):
        if had[-k:] == more[:k] and any(line.strip() for line in more[:k]):
            return "\n".join([*had, *more[k:]])
    return "\n".join([*had, *more])


def parse(text: str, *, inside: str = "", so_far: str = "") -> Part:
    """Read an answer. ``inside`` / ``so_far``: the file the answer before was cut off in; this one goes on with it,
    unless it begins the same file again."""
    text = (text or "").replace("\r\n", "\n")
    lines = text.split("\n")
    first = next((line for line in lines if line.strip()), "")
    part, path, body = Part(), "", []
    if inside and not (_OPEN.match(first) or _DELETE.match(first) or _DONE.match(first)):
        path = inside
        if _CHATTER.match(first):
            lines = lines[lines.index(first) + 1:]
    outside: list[str] = []

    def keep(whole: bool) -> None:
        joined = _joined(so_far, body) if path == inside and so_far and not restarted else "\n".join(body)
        if whole:
            part.files[path] = _content(joined.split("\n"))
        else:
            part.open_path, part.open_text = path, joined

    restarted = False
    for line in lines:
        if path:
            if _CLOSE.match(line) or (_CLOSE_AT_END.search(line) and not _OPEN.match(line)):
                if not _CLOSE.match(line):  # "    return x</file>"
                    body.append(_CLOSE_AT_END.sub("", line))
                keep(True)
                path, body = "", []
            else:
                body.append(line)
            continue
        opened = _OPEN.match(line)
        if opened:
            path, body = opened["path"].strip(), []
            restarted = restarted or path == inside
            rest = opened["rest"]
            if _CLOSE_AT_END.search(rest):  # everything on one line
                body.append(_CLOSE_AT_END.sub("", rest))
                keep(True)
                path, body = "", []
            elif rest.strip():
                body.append(rest)
        elif _DELETE.match(line):
            part.deletes.append(_DELETE.match(line)["path"].strip())
        elif _DONE.match(line):
            part.done = True
        else:
            outside.append(line)
    if path:  # cut off: the last line may be only half of it
        if len(body) > 1 or (body and path == inside):
            body = body[:-1]
        keep(False)
    part.commands = [m["command"] for m in _RUN.finditer("\n".join(outside)) if m["command"]]
    if part.empty():
        _from_json(text, part)
    return part


def _from_json(text: str, part: Part) -> None:
    from app.services.llm_router import extract_json

    if "{" not in text:
        return
    try:
        data = extract_json(text)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    for item in data.get("files") or []:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("content"), str):
            part.files[item["path"]] = item["content"]
    part.deletes = [str(d) for d in data.get("deletes") or []]
    part.commands = [str(c) for c in data.get("commands") or []]
    part.done, part.notes, part.json = data.get("done") is True, str(data.get("notes") or ""), True


def go_on(part: Part, files: dict[str, str]) -> str:
    """The request to go on after an answer that did not end with ``<done/>``."""
    said = "Your answer is not finished: it did not end with <done/>."
    if files:
        said += "\nComplete already, do not write them again: " + ", ".join(files) + "."
    if part.open_path:
        tail = "\n".join(part.open_text.split("\n")[-TAIL_LINES:])
        said += (f"\nYou were cut off inside {part.open_path}. Its last lines so far are:\n{tail}\n\nGo on with the "
                 f"very next line of {part.open_path}: do not repeat these lines and do not open the file again. "
                 "Close it with </file>.")
    return said + ("\nThen write what is still missing in the same form (files, deletions, commands) and end with "
                   "<done/>. If nothing is missing, write only <done/>.")


async def ask(request: Callable[[dict[str, str], str], Awaitable[tuple[str, str | None]]], *,
              say: Callable[[str], Awaitable[None]] | None = None) -> tuple[dict[str, Any], str | None]:
    """A whole change set, over as many answers as it takes. ``request(files, more)`` asks the model: ``files`` are the
    ones it has finished, ``more`` is the request to go on ("" the first time). Returns the change as
    ``{"files", "deletes", "commands", "done", "notes"}`` and the model that answered. Raises ValueError when an answer
    holds nothing to go on with."""
    files: dict[str, str] = {}
    deletes: list[str] = []
    commands: list[str] = []
    part, provider, more = Part(), None, ""
    for n in range(MAX_PARTS):
        before = (len(files), len(part.open_text))
        text, provider = await request(files, more)
        part = parse(text, inside=part.open_path, so_far=part.open_text)
        files.update(part.files)
        deletes += [d for d in part.deletes if d not in deletes]
        commands += [c for c in part.commands if c not in commands]
        if (part.done and not part.open_path) or part.json:
            break
        if part.empty() or (n and not part.files and (len(files), len(part.open_text)) == before):
            if files and not part.open_path:
                break  # it has nothing to add: judged by what is there
            raise ValueError("the answer held no complete file")
        more = go_on(part, files)
        if say is not None and n + 1 < MAX_PARTS:
            await say(f"The change is long - going on with {part.open_path or 'the next file'}")
    complete = part.done and not part.open_path
    return ({"files": [{"path": p, "content": c} for p, c in files.items()], "deletes": deletes, "commands": commands,
             "done": complete, "notes": part.notes}, provider)
