"""Play chess against the computer on lichess.org in the built-in browser (recipe ``lichess-play-computer``).

What the site looks like is DATA (``site`` of training/recipes/lichess-play-computer.json: start URL, button texts,
the chessground board's CSS selectors); this module only reads the board, decides with :mod:`engine` and clicks:

1. open the start page in an AI tab of the built-in browser; a bot check / captcha (Cloudflare "Just a moment...")
   stops the run honestly - the AI never interacts with bot checks (app/services/browser/blockpage.py);
2. "Play with the computer" -> strength level -> colour: lichess starts a game against its own engine (never a game
   against a person);
3. every turn: the pieces are read from the board (``piece`` elements with their ``translate()`` position and the
   board's orientation), cross-checked with the move list replayed by our own move generator (castling and en passant
   rights come from there), the move is chosen by :func:`engine.best_move` and played by clicking its two squares
   (and the queen when a pawn promotes); the move list must then show it, else the run stops;
4. until checkmate, stalemate, a draw or resignation on the page, or the move / time budget.

Every click is a legal move of the position on the screen: moves come only from the legal move generator.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from app.services import recipes
from app.services.chess.engine import EMPTY, Move, Position, best_move, replay

logger = logging.getLogger(__name__)

__all__ = ["BrowserChessPage", "ChessError", "ChessPage", "board_from_snapshot", "play_game", "position_from",
           "run_lichess", "square_point"]

ROLES = {"pawn": "p", "knight": "n", "bishop": "b", "rook": "r", "queen": "q", "king": "k"}
#: The board read in the page (selectors come from the recipe's ``site.board``).
SNAPSHOT_JS = r"""(sel) => {
  const pick = (q) => { try { return document.querySelector(q); } catch (e) { return null; } };
  const all = (q) => { try { return Array.from(document.querySelectorAll(q)); } catch (e) { return []; } };
  const board = pick(sel.board);
  const statusEl = sel.status ? pick(sel.status) : null;
  const out = {url: location.href, title: document.title, board: !!board,
               status: statusEl ? (statusEl.innerText || '').trim().slice(0, 200) : '',
               promotion: !!(sel.promotion && pick(sel.promotion))};
  if (!board) return out;
  const r = board.getBoundingClientRect();
  const wrap = sel.wrap ? board.closest(sel.wrap) || pick(sel.wrap) : null;
  out.orientation = wrap && wrap.classList.contains(sel.black_orientation || 'orientation-black') ? 'black' : 'white';
  out.rect = {x: r.x, y: r.y, w: r.width, h: r.height};
  out.pieces = [];
  for (const p of all(sel.board + ' ' + (sel.piece || 'piece'))) {
    const cls = p.classList;
    if (cls.contains('ghost') || cls.contains('fading') || cls.contains('dragging')) continue;
    const m = /translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)/.exec(p.style.transform || '');
    if (!m) continue;
    const color = cls.contains('white') ? 'w' : cls.contains('black') ? 'b' : '';
    const role = ['pawn', 'knight', 'bishop', 'rook', 'queen', 'king'].find((x) => cls.contains(x)) || '';
    out.pieces.push({color: color, role: role, x: parseFloat(m[1]), y: parseFloat(m[2]),
                     anim: cls.contains('anim')});
  }
  out.moves = all(sel.moves || 'kwdb').map((e) => (e.innerText || e.textContent || '').trim()).filter((t) => t);
  return out;
}"""
#: The centre of the first visible element showing one of the texts (case-insensitive), or of a CSS selector.
FIND_JS = r"""([texts, selector]) => {
  const visible = (e) => { const r = e.getBoundingClientRect(); return r.width > 2 && r.height > 2 &&
    getComputedStyle(e).visibility !== 'hidden'; };
  let els = [];
  if (selector) { try { els = Array.from(document.querySelectorAll(selector)); } catch (e) { els = []; } }
  else {
    const want = texts.map((t) => t.toLowerCase());
    els = Array.from(document.querySelectorAll('button, a, label, [role=button], .button'))
      .filter((e) => want.includes((e.innerText || '').trim().toLowerCase()));
  }
  const el = els.find(visible);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {x: r.x + r.width / 2, y: r.y + r.height / 2, text: (el.innerText || el.title || '').trim().slice(0, 60)};
}"""


class ChessError(RuntimeError):
    """The game could not go on (the message is safe to show)."""


class ChessPage(Protocol):
    """What the runner needs from a page (the built-in browser tab, or a fake in the tests)."""

    async def goto(self, url: str) -> None: ...
    async def blocked(self) -> str | None: ...
    async def snapshot(self) -> dict[str, Any]: ...
    async def find(self, texts: list[str], selector: str | None = None) -> dict[str, Any] | None: ...
    async def click(self, x: float, y: float) -> None: ...


# =============================================================================== reading the board
def board_from_snapshot(snap: dict[str, Any]) -> list[str] | None:
    """The 64 squares (a1 = 0) from the pieces' ``translate()`` positions; None while a piece is between squares
    (an animation) or the board is unreadable."""
    rect = snap.get("rect") or {}
    size = float(rect.get("w") or 0) / 8
    if size <= 4:
        return None
    board = [EMPTY] * 64
    black = snap.get("orientation") == "black"
    for piece in snap.get("pieces") or []:
        role = ROLES.get(str(piece.get("role")))
        if role is None or piece.get("color") not in ("w", "b") or piece.get("anim"):
            return None
        col, row = float(piece["x"]) / size, float(piece["y"]) / size
        if abs(col - round(col)) > 0.08 or abs(row - round(row)) > 0.08:
            return None  # moving
        col, row = round(col), round(row)
        if not (0 <= col < 8 and 0 <= row < 8):
            return None
        file, rank = (7 - col, row) if black else (col, 7 - row)
        board[rank * 8 + file] = role.upper() if piece["color"] == "w" else role
    return board


def square_point(snap: dict[str, Any], square: int) -> tuple[float, float]:
    """The centre of a square in page coordinates (CSS pixels)."""
    rect = snap["rect"]
    size = float(rect["w"]) / 8
    file, rank = square % 8, square // 8
    col, row = (7 - file, rank) if snap.get("orientation") == "black" else (file, 7 - rank)
    return float(rect["x"]) + (col + 0.5) * size, float(rect["y"]) + (row + 0.5) * size


def _san_moves(snap: dict[str, Any]) -> list[str]:
    """The move list (move numbers, results and decorations dropped)."""
    out = []
    for text in snap.get("moves") or []:
        token = re.sub(r"^\d+\.+\s*", "", str(text).strip())
        token = token.split()[0] if token else ""
        if token and not re.fullmatch(r"(?:1-0|0-1|½-½|1/2-1/2|\*|\d+\.*)", token):
            out.append(token)
    return out


def position_from(snap: dict[str, Any]) -> tuple[Position | None, list[str]]:
    """The position on the page: the move list replayed (full rights), checked against the pieces; when the list
    cannot be read, the pieces with the side to move from the number of moves and castling rights only where king
    and rook still stand at home. (None, moves) while the board is in motion."""
    board = board_from_snapshot(snap)
    sans = _san_moves(snap)
    if board is None:
        return None, sans
    try:
        pos = replay(sans)
        if pos.board == board:
            return pos, sans
    except ValueError:
        logger.debug("move list not replayable: %s", sans[-6:])
    turn = "w" if len(sans) % 2 == 0 else "b"
    rights = "".join(flag for flag, king, rook, k_sq, r_sq in (
        ("K", "K", "R", 4, 7), ("Q", "K", "R", 4, 0), ("k", "k", "r", 60, 63), ("q", "k", "r", 60, 56))
        if board[k_sq] == king and board[r_sq] == rook)
    return Position(board, turn, rights, None, 0, len(sans) // 2 + 1), sans


# =============================================================================== the built-in browser page
class BrowserChessPage:
    """A built-in browser AI tab (app/services/browser): navigation, the honest bot-check detection, page reads,
    clicks shown as AI actions in the live view; stops when the user takes the tab over."""

    def __init__(self, tab_id: str, selectors: dict[str, Any] | None = None) -> None:
        self.tab_id = tab_id
        self.selectors = dict(selectors or {})

    async def goto(self, url: str) -> None:
        from app.services.browser import service

        res = await service.navigate(self.tab_id, url, by_ai=True)
        if res.get("error"):
            raise ChessError(f"lichess.org could not be opened: {res['error']}")

    async def blocked(self) -> str | None:
        from app.services.browser import blockpage, service

        block = await service.site_block(self.tab_id)
        return blockpage.message(block) if block else None

    async def snapshot(self) -> dict[str, Any]:
        from app.services.browser import service

        runtime = service.rt()
        return await runtime.call(runtime.evaluate_inner, self.tab_id, SNAPSHOT_JS, self.selectors) or {}

    async def find(self, texts: list[str], selector: str | None = None) -> dict[str, Any] | None:
        from app.services.browser import service

        runtime = service.rt()
        return await runtime.call(runtime.evaluate_inner, self.tab_id, FIND_JS, [texts, selector])

    async def click(self, x: float, y: float) -> None:
        from app.services.browser import service

        runtime = service.rt()
        service.guard_ai(self.tab_id, "Playing chess")  # raises UserTookOver once the user took the tab
        runtime.ai_action(self.tab_id, "click", "Chess move", point=(int(x), int(y)))
        await runtime.call(runtime.click_point_inner, self.tab_id, x, y)


# =============================================================================== the game
Say = Callable[[str], Awaitable[None]]


async def _stable_snapshot(page: ChessPage, tries: int = 8) -> dict[str, Any]:
    """A snapshot whose pieces stand still (two reads agree), the last read otherwise."""
    last: dict[str, Any] = {}
    for _ in range(tries):
        snap = await page.snapshot()
        if snap.get("board") and board_from_snapshot(snap) is not None and last \
                and board_from_snapshot(last) == board_from_snapshot(snap) and snap.get("moves") == last.get("moves"):
            return snap
        last = snap
        await asyncio.sleep(0.25)
    return last


async def start_game(page: ChessPage, site: dict[str, Any], *, level: int, color: str, say: Say) -> dict[str, Any]:
    """From the start page to a running game against lichess's computer."""
    await say("Opening lichess.org in the built-in browser…")
    await page.goto(str(site["start_url"]))
    why = await page.blocked()
    if why:
        first = why.split(". ")[0].rstrip(".")
        raise ChessError(f"{first}. lichess.org shows a bot check to the built-in browser - nothing was played "
                         "(the AI does not interact with bot checks; the game can be played in your own browser).")
    snap = await page.snapshot()
    if not snap.get("board") or snap.get("status"):
        opener = await page.find(list(site["open_texts"]))
        if opener is None:
            raise ChessError("“Play with the computer” was not found on lichess.org - nothing was played.")
        await page.click(opener["x"], opener["y"])
        await asyncio.sleep(1.0)
        level_el = await page.find([], str(site["level_selector"]).replace("{level}", str(level)))
        if level_el is not None:
            await page.click(level_el["x"], level_el["y"])
        else:
            await say(f"The strength level {level} was not found - keeping lichess's choice.")
        side = await page.find([], str(site["color_selectors"][color]))
        if side is None:
            raise ChessError(f"The “{color}” button of lichess's computer game was not found - nothing was played.")
        await page.click(side["x"], side["y"])
    deadline = time.monotonic() + float(site.get("start_timeout_s") or 20)
    while time.monotonic() < deadline:
        snap = await _stable_snapshot(page, 3)
        if snap.get("board") and board_from_snapshot(snap) is not None and not snap.get("status"):
            return snap
        await asyncio.sleep(0.5)
    raise ChessError("The game board did not appear on lichess.org - nothing was played.")


async def _play_one(page: ChessPage, snap: dict[str, Any], pos: Position, move: Move) -> None:
    for square in (move.frm, move.to):
        x, y = square_point(snap, square)
        await page.click(x, y)
        await asyncio.sleep(0.15)
    if move.promo:
        await asyncio.sleep(0.4)
        promo = await page.snapshot()
        if promo.get("promotion"):  # chessground puts the queen on the target square itself
            x, y = square_point(snap, move.to)
            await page.click(x, y)


async def play_game(page: ChessPage, site: dict[str, Any], *, level: int = 1, color: str = "white",
                    max_moves: int = 40, time_budget_s: float = 480, think_s: float = 1.5,
                    say: Say | None = None) -> dict[str, Any]:
    """Start a game against lichess's computer and play it. Returns what happened (moves in SAN, the result)."""
    async def _quiet(message: str) -> None:
        return None

    say = say or _quiet
    started = time.monotonic()
    snap = await start_game(page, site, level=level, color=color, say=say)
    me = "b" if snap.get("orientation") == "black" else "w"
    await say(f"Game started: Elvin plays {'black' if me == 'b' else 'white'} against lichess's computer "
              f"(level {level}).")
    played: list[str] = []
    sans: list[str] = []
    result = ""
    while True:
        if time.monotonic() - started > time_budget_s:
            result = "time budget reached - the game stays open in the browser tab"
            break
        snap = await _stable_snapshot(page)
        if snap.get("status"):
            result = snap["status"]
            break
        pos, sans = position_from(snap)
        if pos is None:
            await asyncio.sleep(0.5)
            continue
        over = pos.outcome()
        if over:
            result = over
            break
        if pos.turn != me:
            await asyncio.sleep(0.6)  # lichess's computer is thinking
            continue
        if len(played) >= max_moves:
            result = f"stopped after {max_moves} moves (move budget) - the game stays open in the browser tab"
            break
        move = await asyncio.to_thread(best_move, pos, max_seconds=think_s)
        if move is None:
            result = pos.outcome() or "no legal move"
            break
        san = pos.san(move)
        await say(f"Move {pos.fullmove}: {san}")
        await _play_one(page, snap, pos, move)
        pushed = pos.push(move)
        replies = {tuple(pushed.push(m).board) for m in pushed.legal_moves()}
        deadline = time.monotonic() + 8
        while True:  # the move must show up on the board (maybe with the computer's quick reply), else stop
            check = await _stable_snapshot(page, 4)
            after, listed = position_from(check)
            if after is not None and (after.board == pushed.board or tuple(after.board) in replies):
                break
            if listed[len(sans):len(sans) + 1] == [san.rstrip("+#")] or listed[len(sans):len(sans) + 1] == [san]:
                break
            if check.get("status"):
                break
            if time.monotonic() > deadline:
                raise ChessError(f"lichess did not accept {san} (the board did not change) - stopped after "
                                 f"{len(played)} move(s).")
            await asyncio.sleep(0.4)
        played.append(san)
    return {"ok": True, "my_color": "black" if me == "b" else "white", "moves_played": played,
            "game_moves": sans, "result": result, "url": snap.get("url")}


# =============================================================================== the recipe runner
@recipes.browser_runner("chess.lichess")
async def run_lichess(ctx: Any, recipe: recipes.Recipe, values: dict[str, Any], *, dry_run: bool = False,
                      approval_ref: int | None = None) -> dict[str, Any]:
    """device.run_recipe for ``lichess-play-computer``: one AI tab of the built-in browser."""
    from app.services.browser import service
    from app.services.browser.runtime import UserTookOver

    site = dict(recipe.data.get("site") or {})
    runtime = service.rt()
    enabled, why = runtime.enabled()
    if not enabled:
        return {"ok": False, "done": False, "error": f"The built-in browser is not available: {why}",
                "retryable": False}

    async def say(message: str) -> None:
        with contextlib.suppress(Exception):
            if ctx is not None and getattr(ctx, "step", None):
                await ctx.say(message)

    try:
        tab_id = await service.resolve_tab(None, create=True)
        page = BrowserChessPage(tab_id, site.get("board"))
        if dry_run:
            await page.goto(str(site["start_url"]))
            blocked = await page.blocked()
            opener = None if blocked else await page.find(list(site["open_texts"]))
            message = (f"Dry run: {blocked}" if blocked else
                       f"Dry run: lichess.org is reachable; “Play with the computer” "
                       f"{'is there' if opener else 'was not found'}. Nothing was clicked.")
            return {"ok": not blocked and opener is not None, "done": False, "dry_run": True, "message": message,
                    "summary": message, "recipe": recipe.id, "tab": tab_id}
        level = int(values.get("level") or 1)
        color = str(values.get("color") or "white")
        report = await play_game(page, site, level=level, color=color, max_moves=int(values.get("max_moves") or 40),
                                 time_budget_s=float(site.get("time_budget_s") or 480), say=say)
    except ChessError as exc:
        return {"ok": False, "done": False, "error": str(exc), "message": str(exc), "retryable": False,
                "recipe": recipe.id}
    except UserTookOver:
        message = "You took over the browser tab - Elvin stopped playing."
        return {"ok": False, "done": False, "error": message, "message": message, "retryable": False}
    except service.BrowserError as exc:
        return {"ok": False, "done": False, "error": str(exc), "message": str(exc), "retryable": False}
    moves = report["moves_played"]
    message = (f"Played {len(moves)} move(s) as {report['my_color']} against lichess's computer "
               f"(level {level}): {' '.join(moves[:60])}. Result: {report['result'] or 'game in progress'}.")
    return {"ok": True, "done": True, "message": message, "summary": message, "recipe": recipe.id, **report,
            "artifacts": [{"type": "link", "url": report["url"], "title": "The game on lichess.org"}]
            if str(report.get("url") or "").startswith("https://") else []}

