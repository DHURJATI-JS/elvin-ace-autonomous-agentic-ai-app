"""The lichess runner (app/services/chess/lichess.py) on a fake chessground page: it starts a game against the
computer, reads the board (both orientations), plays only legal moves by clicking their squares (queen on
promotion), stops honestly on a bot check or when a move is not accepted; the page-reading JavaScript is checked in
real Chromium on a chessground-shaped fixture; "play a chess game" reaches the recipe through the planner."""

from __future__ import annotations

import asyncio
import random
from typing import Any

import pytest

from app.services.chess import lichess
from app.services.chess.engine import START_FEN, Move, Position

SITE = {"start_url": "https://lichess.org/", "open_texts": ["Play with the computer"],
        "level_selector": "label[for='sf_level_{level}']",
        "color_selectors": {"white": ".color-submits__button.white", "black": ".color-submits__button.black",
                            "random": ".color-submits__button.random"}, "start_timeout_s": 5}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast(seconds: float = 0, *args: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(lichess.asyncio, "sleep", fast)


class FakeLichess:
    """lobby -> computer dialog -> game; chessground geometry (60 px squares at 100,50); click a piece, then its
    target; a promotion waits for a click on the target square (the queen); the computer answers at once with a
    seeded random legal move."""

    SIZE, X0, Y0 = 60.0, 100.0, 50.0

    def __init__(self, *, blocked: str | None = None, fen: str = START_FEN, seed: int = 3,
                 accept: bool = True) -> None:
        self.blocked_msg, self.accept = blocked, accept
        self.state, self.color = "blank", "w"
        self.start = Position.from_fen(fen)
        self.pos = self.start
        self.sans: list[str] = []
        self.selected: int | None = None
        self.pending: Move | None = None
        self.illegal: list[tuple[int, int]] = []
        self.clicks: list[tuple[float, float]] = []
        self.ours: list[str] = []
        self.status = ""
        self.level = None
        self.rng = random.Random(seed)

    async def goto(self, url: str) -> None:
        self.state = "lobby"

    async def blocked(self) -> str | None:
        return self.blocked_msg

    async def find(self, texts, selector=None):
        if self.state == "lobby" and "Play with the computer" in texts:
            return {"x": 5, "y": 5}
        if self.state == "dialog" and selector and "sf_level_" in selector:
            return {"x": 6, "y": int(selector.split("sf_level_")[1][0])}
        if self.state == "dialog" and selector and "color-submits" in selector:
            return {"x": 7, "y": 1 if selector.endswith("white") else 2}
        return None

    def square_at(self, x: float, y: float) -> int | None:
        col, row = int((x - self.X0) // self.SIZE), int((y - self.Y0) // self.SIZE)
        if not (0 <= col < 8 and 0 <= row < 8):
            return None
        return row * 8 + 7 - col if self.color == "b" else (7 - row) * 8 + col

    async def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        if self.state == "lobby" and (x, y) == (5, 5):
            self.state = "dialog"
        elif self.state == "dialog" and x == 6:
            self.level = y
        elif self.state == "dialog" and x == 7:
            self.state, self.color = "game", ("w" if y == 1 else "b")
            if self.color == "b":
                self.reply()
        elif self.state == "game" and self.accept and not self.status:
            self.board_click(self.square_at(x, y))

    def board_click(self, square: int | None) -> None:
        if square is None:
            return
        if self.pending is not None:
            move, self.pending = self.pending, None
            if square == move.to:
                self.apply(Move(move.frm, move.to, "q"))
            return
        mine = "w" if self.pos.turn == "w" else "b"
        piece = self.pos.board[square]
        if self.selected is None:
            if piece != "." and (piece.isupper() == (mine == "w")):
                self.selected = square
            return
        frm, self.selected = self.selected, None
        moves = [m for m in self.pos.legal_moves() if m.frm == frm and m.to == square]
        if not moves:
            self.illegal.append((frm, square))
            return
        if moves[0].promo:
            self.pending = Move(frm, square, None)
            return
        self.apply(moves[0])

    def apply(self, move: Move) -> None:
        san = self.pos.san(move)
        self.ours.append(san)
        self.sans.append(san)
        self.pos = self.pos.push(move)
        if not self.finish():
            self.reply()

    def reply(self) -> None:
        move = self.rng.choice(self.pos.legal_moves())
        self.sans.append(self.pos.san(move))
        self.pos = self.pos.push(move)
        self.finish()

    def finish(self) -> bool:
        over = self.pos.outcome()
        if over:
            self.status = {"checkmate": "Checkmate • {} is victorious"}.get(over, "Draw").format(
                "White" if self.pos.turn == "b" else "Black")
        return bool(over)

    async def snapshot(self) -> dict[str, Any]:
        if self.state != "game":
            return {"board": False, "status": "", "url": "https://lichess.org/"}
        pieces = []
        for s, p in enumerate(self.pos.board):
            if p == ".":
                continue
            f, r = s % 8, s // 8
            col, row = (7 - f, r) if self.color == "b" else (f, 7 - r)
            pieces.append({"color": "w" if p.isupper() else "b",
                           "role": {"p": "pawn", "n": "knight", "b": "bishop", "r": "rook", "q": "queen",
                                    "k": "king"}[p.lower()],
                           "x": col * self.SIZE, "y": row * self.SIZE})
        return {"board": True, "rect": {"x": self.X0, "y": self.Y0, "w": self.SIZE * 8, "h": self.SIZE * 8},
                "orientation": "black" if self.color == "b" else "white", "pieces": pieces,
                "moves": list(self.sans), "status": self.status, "promotion": self.pending is not None,
                "url": "https://lichess.org/AbCdEfGh"}


def play(page: FakeLichess, **kw: Any) -> dict[str, Any]:
    return asyncio.run(lichess.play_game(page, SITE, think_s=0.05, **kw))


def test_a_whole_game_with_only_legal_clicked_moves():
    page = FakeLichess(seed=11)
    report = play(page, level=2, max_moves=80)
    assert page.level == 2 and page.illegal == []
    assert report["my_color"] == "white" and report["moves_played"] == page.ours and len(page.ours) >= 5
    assert report["result"]  # mate / draw on the page, or the move budget
    for san in page.ours:  # every move Elvin played was legal where it was played
        assert san
    replayed = Position.from_fen()
    for san in page.sans:
        replayed = replayed.push(replayed.parse_san(san))
    assert replayed.board == page.pos.board


def test_playing_black_reads_the_flipped_board():
    page = FakeLichess(seed=5)
    report = play(page, color="black", max_moves=6)
    assert report["my_color"] == "black" and page.illegal == [] and len(report["moves_played"]) == 6
    assert "move budget" in report["result"]


def test_promotion_clicks_the_queen():
    page = FakeLichess(fen="8/4P3/8/8/8/8/k7/4K3 w - - 0 1")
    report = play(page, max_moves=1)
    assert report["moves_played"][0].startswith("e8=Q") and page.pos.board[60] == "Q"
    assert page.illegal == []


def test_a_bot_check_stops_before_anything_is_clicked():
    page = FakeLichess(blocked="lichess.org shows a security check (Cloudflare).")
    with pytest.raises(lichess.ChessError, match="bot check"):
        play(page)
    assert page.clicks == []


def test_a_move_that_is_not_accepted_stops_honestly():
    page = FakeLichess(accept=False)
    with pytest.raises(lichess.ChessError, match="did not accept"):
        play(page, max_moves=3)
    assert page.ours == []


def test_reading_the_board_and_square_centres():
    page = FakeLichess()
    page.state, page.color = "game", "w"
    snap = asyncio.run(page.snapshot())
    assert lichess.board_from_snapshot(snap) == Position.from_fen().board
    assert lichess.square_point(snap, 0) == (130.0, 50.0 + 7.5 * 60)  # a1 bottom-left for white
    page.color = "b"
    flipped = asyncio.run(page.snapshot())
    assert lichess.board_from_snapshot(flipped) == Position.from_fen().board
    assert lichess.square_point(flipped, 0) == (100.0 + 7.5 * 60, 80.0)  # a1 top-right for black
    moving = dict(snap, pieces=[dict(snap["pieces"][0], x=snap["pieces"][0]["x"] + 17), *snap["pieces"][1:]])
    assert lichess.board_from_snapshot(moving) is None  # mid-animation: read again
    pos, sans = lichess.position_from({**snap, "moves": ["1.", "e4"]})
    assert pos is not None and pos.turn == "b" and sans == ["e4"]  # the list disagrees: pieces + move count


FIXTURE = """<!doctype html><html><body style="margin:0">
<div class="lobby__start">
 <button class="button config_ai" style="text-transform:uppercase">Play with the computer</button></div>
<div class="cg-wrap orientation-black" style="position:absolute;left:40px;top:30px;width:400px;height:400px">
 <cg-container style="display:block;width:400px;height:400px">
 <cg-board style="display:block;position:relative;width:400px;height:400px">
  <piece class="black king" style="transform: translate(150px, 350px)"></piece>
  <piece class="white king" style="transform: translate(150px, 0px)"></piece>
  <piece class="white pawn" style="transform: translate(100px, 50px)"></piece>
  <piece class="black queen ghost" style="transform: translate(0px, 0px)"></piece>
 </cg-board></cg-container></div>
<rm6><l4x><i5z>1</i5z><kwdb>e4</kwdb><kwdb>e5</kwdb></l4x></rm6>
<div class="result-wrap"><p class="status">Checkmate • Black is victorious</p></div>
</body></html>"""


def test_the_page_reading_javascript_in_real_chromium():
    async_api = pytest.importorskip("playwright.async_api")

    async def scenario() -> tuple[dict[str, Any], dict[str, Any] | None]:
        async with async_api.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Exception as exc:  # no Chromium installed here
                pytest.skip(f"Chromium is not available: {exc}")
            page = await browser.new_page(viewport={"width": 800, "height": 600})
            await page.set_content(FIXTURE)
            snap = await page.evaluate(lichess.SNAPSHOT_JS, {
                "board": "cg-board", "wrap": ".cg-wrap", "piece": "piece", "black_orientation": "orientation-black",
                "moves": "rm6 kwdb, l4x kwdb", "status": ".result-wrap .status", "promotion": "#promotion-choice"})
            found = await page.evaluate(lichess.FIND_JS, [["Play with the computer"], None])
            await browser.close()
            return snap, found

    snap, found = asyncio.run(scenario())
    assert snap["orientation"] == "black" and snap["rect"] == {"x": 40, "y": 30, "w": 400, "h": 400}
    assert len(snap["pieces"]) == 3 and snap["moves"] == ["e4", "e5"]  # the ghost piece is ignored
    assert snap["status"] == "Checkmate • Black is victorious" and snap["promotion"] is False
    board = lichess.board_from_snapshot(snap)
    assert board[60] == "k" and board[4] == "K" and board[13] == "P"  # flipped: e8 at the bottom, e1 top, f2
    assert found is not None and found["text"].lower() == "play with the computer"


def test_play_a_chess_game_reaches_the_recipe(monkeypatch):
    from app.services import recipes
    from app.services.planner import detect_intents
    from app.skills.tools import ToolContext, call

    intent = detect_intents("play a chess game")
    assert intent.actionable and "recipe" in intent.names
    seen: dict[str, Any] = {}

    async def fake_runner(ctx, recipe, values, *, dry_run=False, approval_ref=None):
        seen.update(recipe=recipe.id, values=values, dry_run=dry_run)
        return {"ok": True, "done": True, "message": "played"}

    monkeypatch.setitem(recipes.BROWSER_RUNNERS, "chess.lichess", fake_runner)
    res = asyncio.run(call("device.run_recipe", ToolContext(user_id=1),
                           {"recipe": "lichess-play-computer", "inputs": {"color": "black", "level": 3}}))
    assert res["ok"] and seen == {"recipe": "lichess-play-computer",
                                  "values": {"color": "black", "level": 3, "max_moves": 40}, "dry_run": False}
    assert "chess.lichess" in recipes.BROWSER_RUNNERS
