"""A small chess move generator and player, written for Elvin Ace (MIT, no third-party chess library).

* :class:`Position` - FEN in / out, pseudo-legal and legal moves (castling through unattacked squares only, en
  passant, all four promotions), check / checkmate / stalemate, SAN out (with disambiguation, ``+`` / ``#``) and SAN /
  UCI in. Squares are 0..63 (a1 = 0, h1 = 7, a8 = 56); pieces are ``PNBRQK`` (white) / ``pnbrqk`` (black).
* :func:`best_move` - iterative-deepening alpha-beta (captures first, quiescence on captures) on a simple evaluation
  of its own: material, centralised minor pieces, advanced pawns, rooks on open files, a sheltered king in the
  middlegame and an active king in the endgame. Strong enough for "play a game against the computer"; it is not a
  serious engine. Bounded by a node budget and a time budget.

Correctness is checked with perft counts of well-known positions (tests/test_chess_engine.py).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

FILES = "abcdefgh"
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
EMPTY = "."
VALUES = {"P": 100, "N": 320, "B": 330, "R": 500, "Q": 900, "K": 0}
MATE = 100_000

_KNIGHT = ((1, 2), (2, 1), (2, -1), (1, -2), (-1, -2), (-2, -1), (-2, 1), (-1, 2))
_KING = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))
_DIAGONAL = ((1, 1), (1, -1), (-1, 1), (-1, -1))
_STRAIGHT = ((1, 0), (-1, 0), (0, 1), (0, -1))


def _targets(offsets: tuple[tuple[int, int], ...]) -> list[tuple[int, ...]]:
    out = []
    for s in range(64):
        f, r = s % 8, s // 8
        out.append(tuple((r + dr) * 8 + f + df for df, dr in offsets if 0 <= f + df < 8 and 0 <= r + dr < 8))
    return out


def _rays(directions: tuple[tuple[int, int], ...]) -> list[tuple[tuple[int, ...], ...]]:
    out = []
    for s in range(64):
        f, r = s % 8, s // 8
        rays = []
        for df, dr in directions:
            ray, nf, nr = [], f + df, r + dr
            while 0 <= nf < 8 and 0 <= nr < 8:
                ray.append(nr * 8 + nf)
                nf, nr = nf + df, nr + dr
            rays.append(tuple(ray))
        out.append(tuple(rays))
    return out


KNIGHT_TARGETS = _targets(_KNIGHT)
KING_TARGETS = _targets(_KING)
DIAGONAL_RAYS = _rays(_DIAGONAL)
STRAIGHT_RAYS = _rays(_STRAIGHT)


def square_name(s: int) -> str:
    return FILES[s % 8] + str(s // 8 + 1)


def parse_square(name: str) -> int:
    name = name.strip().lower()
    if len(name) != 2 or name[0] not in FILES or name[1] not in "12345678":
        raise ValueError(f"not a square: {name!r}")
    return (int(name[1]) - 1) * 8 + FILES.index(name[0])


def color_of(piece: str) -> str | None:
    if piece == EMPTY:
        return None
    return "w" if piece.isupper() else "b"


def other(color: str) -> str:
    return "b" if color == "w" else "w"


@dataclass(frozen=True)
class Move:
    frm: int
    to: int
    promo: str | None = None  # "q" "r" "b" "n"

    def uci(self) -> str:
        return square_name(self.frm) + square_name(self.to) + (self.promo or "")

    def __str__(self) -> str:
        return self.uci()


class Position:
    __slots__ = ("board", "castling", "ep", "fullmove", "halfmove", "turn")

    def __init__(self, board: list[str], turn: str = "w", castling: str = "KQkq", ep: int | None = None,
                 halfmove: int = 0, fullmove: int = 1) -> None:
        self.board = board
        self.turn = turn
        self.castling = "".join(c for c in "KQkq" if c in castling)
        self.ep = ep
        self.halfmove = halfmove
        self.fullmove = fullmove

    # ------------------------------------------------------------------ FEN
    @classmethod
    def from_fen(cls, fen: str = START_FEN) -> Position:
        parts = fen.split()
        if len(parts) < 4:
            raise ValueError("FEN needs at least 4 fields")
        rows = parts[0].split("/")
        if len(rows) != 8:
            raise ValueError("FEN needs 8 ranks")
        board = [EMPTY] * 64
        for i, row in enumerate(rows):
            rank, f = 7 - i, 0
            for ch in row:
                if ch.isdigit():
                    f += int(ch)
                elif ch in "PNBRQKpnbrqk":
                    if f > 7:
                        raise ValueError("FEN rank too long")
                    board[rank * 8 + f] = ch
                    f += 1
                else:
                    raise ValueError(f"bad FEN character {ch!r}")
            if f != 8:
                raise ValueError("FEN rank has the wrong length")
        turn = parts[1] if parts[1] in ("w", "b") else "w"
        castling = "" if parts[2] == "-" else parts[2]
        ep = None if parts[3] == "-" else parse_square(parts[3])
        half = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        full = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 1
        return cls(board, turn, castling, ep, half, full)

    def fen(self) -> str:
        rows = []
        for rank in range(7, -1, -1):
            row, gap = "", 0
            for f in range(8):
                piece = self.board[rank * 8 + f]
                if piece == EMPTY:
                    gap += 1
                else:
                    row += (str(gap) if gap else "") + piece
                    gap = 0
            rows.append(row + (str(gap) if gap else ""))
        ep = square_name(self.ep) if self.ep is not None else "-"
        return f"{'/'.join(rows)} {self.turn} {self.castling or '-'} {ep} {self.halfmove} {self.fullmove}"

    def placement(self) -> str:
        return self.fen().split()[0]

    def copy(self) -> Position:
        return Position(self.board[:], self.turn, self.castling, self.ep, self.halfmove, self.fullmove)

    # ------------------------------------------------------------------ attacks
    def king(self, color: str) -> int:
        target = "K" if color == "w" else "k"
        try:
            return self.board.index(target)
        except ValueError:
            return -1

    def attacked(self, s: int, by: str) -> bool:
        """Is square ``s`` attacked by a piece of colour ``by``?"""
        board = self.board
        f, r = s % 8, s // 8
        if by == "w":
            pawn, knight, bishop, rook, queen, king = "P", "N", "B", "R", "Q", "K"
            pr = r - 1
        else:
            pawn, knight, bishop, rook, queen, king = "p", "n", "b", "r", "q", "k"
            pr = r + 1
        if 0 <= pr < 8:
            if f > 0 and board[pr * 8 + f - 1] == pawn:
                return True
            if f < 7 and board[pr * 8 + f + 1] == pawn:
                return True
        if any(board[t] == knight for t in KNIGHT_TARGETS[s]):
            return True
        if any(board[t] == king for t in KING_TARGETS[s]):
            return True
        for ray in DIAGONAL_RAYS[s]:
            for t in ray:
                piece = board[t]
                if piece != EMPTY:
                    if piece in (bishop, queen):
                        return True
                    break
        for ray in STRAIGHT_RAYS[s]:
            for t in ray:
                piece = board[t]
                if piece != EMPTY:
                    if piece in (rook, queen):
                        return True
                    break
        return False

    def in_check(self, color: str | None = None) -> bool:
        color = color or self.turn
        k = self.king(color)
        return k >= 0 and self.attacked(k, other(color))

    # ------------------------------------------------------------------ moves
    def pseudo_moves(self) -> list[Move]:
        board, me = self.board, self.turn
        enemy = other(me)
        moves: list[Move] = []
        up, start_rank, last_rank = (8, 1, 7) if me == "w" else (-8, 6, 0)
        for s in range(64):
            piece = board[s]
            if piece == EMPTY or color_of(piece) != me:
                continue
            kind = piece.upper()
            if kind == "P":
                f, r = s % 8, s // 8
                one = s + up
                if 0 <= one < 64 and board[one] == EMPTY:
                    self._pawn_move(moves, s, one, last_rank)
                    two = one + up
                    if r == start_rank and board[two] == EMPTY:
                        moves.append(Move(s, two))
                for df in (-1, 1):
                    if 0 <= f + df < 8:
                        t = one + df
                        if 0 <= t < 64 and (color_of(board[t]) == enemy or t == self.ep):
                            self._pawn_move(moves, s, t, last_rank)
            elif kind == "N":
                moves.extend(Move(s, t) for t in KNIGHT_TARGETS[s] if color_of(board[t]) != me)
            elif kind == "K":
                moves.extend(Move(s, t) for t in KING_TARGETS[s] if color_of(board[t]) != me)
                self._castles(moves, s)
            else:
                rays = ((DIAGONAL_RAYS[s] if kind in "BQ" else ()) + (STRAIGHT_RAYS[s] if kind in "RQ" else ()))
                for ray in rays:
                    for t in ray:
                        occupant = color_of(board[t])
                        if occupant == me:
                            break
                        moves.append(Move(s, t))
                        if occupant is not None:
                            break
        return moves

    @staticmethod
    def _pawn_move(moves: list[Move], s: int, t: int, last_rank: int) -> None:
        if t // 8 == last_rank:
            moves.extend(Move(s, t, p) for p in "qrbn")
        else:
            moves.append(Move(s, t))

    def _castles(self, moves: list[Move], s: int) -> None:
        board, me = self.board, self.turn
        enemy = other(me)
        if me == "w" and s == 4 and board[4] == "K":
            if "K" in self.castling and board[7] == "R" and board[5] == board[6] == EMPTY and \
                    not any(self.attacked(q, enemy) for q in (4, 5, 6)):
                moves.append(Move(4, 6))
            if "Q" in self.castling and board[0] == "R" and board[1] == board[2] == board[3] == EMPTY and \
                    not any(self.attacked(q, enemy) for q in (4, 3, 2)):
                moves.append(Move(4, 2))
        elif me == "b" and s == 60 and board[60] == "k":
            if "k" in self.castling and board[63] == "r" and board[61] == board[62] == EMPTY and \
                    not any(self.attacked(q, enemy) for q in (60, 61, 62)):
                moves.append(Move(60, 62))
            if "q" in self.castling and board[56] == "r" and board[57] == board[58] == board[59] == EMPTY and \
                    not any(self.attacked(q, enemy) for q in (60, 59, 58)):
                moves.append(Move(60, 58))

    def push(self, move: Move) -> Position:
        """The position after ``move`` (a new object; ``self`` is unchanged). The move must be pseudo-legal."""
        board = self.board[:]
        piece = board[move.frm]
        captured = board[move.to]
        kind = piece.upper()
        board[move.to], board[move.frm] = piece, EMPTY
        ep = None
        if kind == "P":
            if move.to == self.ep and move.frm % 8 != move.to % 8 and captured == EMPTY:
                board[move.to - 8 if self.turn == "w" else move.to + 8] = EMPTY  # en passant
                captured = "p" if self.turn == "w" else "P"
            if abs(move.to - move.frm) == 16:
                ep = (move.to + move.frm) // 2
            if move.promo:
                board[move.to] = move.promo.upper() if self.turn == "w" else move.promo.lower()
        elif kind == "K" and abs(move.to - move.frm) == 2:  # castling: the rook jumps over
            rook_from, rook_to = (move.frm + 3, move.frm + 1) if move.to > move.frm else (move.frm - 4, move.frm - 1)
            board[rook_to], board[rook_from] = board[rook_from], EMPTY
        rights = self.castling
        for sq, lost in ((4, "KQ"), (60, "kq"), (0, "Q"), (7, "K"), (56, "q"), (63, "k")):
            if move.frm == sq or move.to == sq:
                rights = "".join(c for c in rights if c not in lost)
        half = 0 if kind == "P" or captured != EMPTY else self.halfmove + 1
        full = self.fullmove + (1 if self.turn == "b" else 0)
        return Position(board, other(self.turn), rights, ep, half, full)

    def legal_moves(self) -> list[Move]:
        me = self.turn
        out = []
        for move in self.pseudo_moves():
            after = self.push(move)
            k = after.king(me)
            if k >= 0 and not after.attacked(k, other(me)):
                out.append(move)
        return out

    # ------------------------------------------------------------------ game state
    def outcome(self) -> str | None:
        """"checkmate", "stalemate", "fifty-move rule", "insufficient material" or None (the game goes on)."""
        if not self.legal_moves():
            return "checkmate" if self.in_check() else "stalemate"
        if self.halfmove >= 100:
            return "fifty-move rule"
        pieces = sorted(p.upper() for p in self.board if p not in (EMPTY, "K", "k"))
        if not pieces or pieces in (["B"], ["N"]):
            return "insufficient material"
        return None

    # ------------------------------------------------------------------ SAN / UCI
    def san(self, move: Move, legal: list[Move] | None = None) -> str:
        legal = self.legal_moves() if legal is None else legal
        piece = self.board[move.frm].upper()
        if piece == "K" and abs(move.to - move.frm) == 2:
            text = "O-O" if move.to % 8 == 6 else "O-O-O"
        else:
            capture = self.board[move.to] != EMPTY or (piece == "P" and move.to == self.ep
                                                       and move.frm % 8 != move.to % 8)
            if piece == "P":
                text = (FILES[move.frm % 8] + "x" if capture else "") + square_name(move.to)
                if move.promo:
                    text += "=" + move.promo.upper()
            else:
                rivals = [m for m in legal if m.to == move.to and m.frm != move.frm
                          and self.board[m.frm].upper() == piece]
                hint = ""
                if rivals:
                    if not any(m.frm % 8 == move.frm % 8 for m in rivals):
                        hint = FILES[move.frm % 8]
                    elif not any(m.frm // 8 == move.frm // 8 for m in rivals):
                        hint = str(move.frm // 8 + 1)
                    else:
                        hint = square_name(move.frm)
                text = piece + hint + ("x" if capture else "") + square_name(move.to)
        after = self.push(move)
        if after.in_check():
            text += "#" if not after.legal_moves() else "+"
        return text

    @staticmethod
    def _clean_san(text: str) -> str:
        text = text.strip().replace("0-0-0", "O-O-O").replace("0-0", "O-O")
        text = text.replace("e.p.", "").rstrip("+#!? ")
        return text

    def parse_san(self, text: str) -> Move:
        want = self._clean_san(text)
        legal = self.legal_moves()
        for move in legal:
            if self._clean_san(self.san(move, legal)) == want:
                return move
        loose = want.replace("x", "").replace("=", "")  # "exd5" written as "ed5", "e8Q" for "e8=Q"
        for move in legal:
            if self._clean_san(self.san(move, legal)).replace("x", "").replace("=", "") == loose:
                return move
        raise ValueError(f"illegal or unknown move {text!r} in {self.fen()}")

    def parse_uci(self, text: str) -> Move:
        text = text.strip().lower()
        move = Move(parse_square(text[:2]), parse_square(text[2:4]), text[4] if len(text) > 4 else None)
        if move not in self.legal_moves():
            raise ValueError(f"illegal move {text!r} in {self.fen()}")
        return move


def perft(position: Position, depth: int) -> int:
    """Number of leaf positions ``depth`` plies deep (the standard move-generator check)."""
    if depth == 0:
        return 1
    moves = position.legal_moves()
    if depth == 1:
        return len(moves)
    return sum(perft(position.push(m), depth - 1) for m in moves)


def replay(sans: list[str], start: str = START_FEN) -> Position:
    """The position after a game's moves in SAN (raises ValueError on an illegal move)."""
    pos = Position.from_fen(start)
    for san in sans:
        pos = pos.push(pos.parse_san(san))
    return pos


# =============================================================================== evaluation + search
def _center(s: int) -> float:
    return max(abs(s % 8 - 3.5), abs(s // 8 - 3.5))  # 0.5 (d4/e4/d5/e5) .. 3.5 (rim)


def evaluate(pos: Position) -> int:
    """Centipawns from the side to move's view (own simple terms: material, centre, pawns, rooks, king)."""
    board = pos.board
    heavy = sum(VALUES[p.upper()] for p in board if p not in (EMPTY, "P", "p", "K", "k"))
    endgame = heavy <= 2600
    pawn_files: dict[str, set[int]] = {"w": set(), "b": set()}
    for s, p in enumerate(board):
        if p in ("P", "p"):
            pawn_files[color_of(p) or "w"].add(s % 8)
    score = 0
    for s, p in enumerate(board):
        if p == EMPTY:
            continue
        color = color_of(p)
        kind = p.upper()
        rank = s // 8 if color == "w" else 7 - s // 8  # 0 = own back rank
        value = VALUES[kind]
        if kind == "N":
            value += int(12 * (3.5 - _center(s)))
        elif kind == "B":
            value += int(6 * (3.5 - _center(s)))
        elif kind == "P":
            value += (rank - 1) * (6 if endgame else 3) + (8 if s % 8 in (3, 4) and rank >= 3 else 0)
        elif kind == "R":
            if s % 8 not in pawn_files[color or "w"]:
                value += 12 if s % 8 not in pawn_files[other(color or "w")] else 6
        elif kind == "K":
            if endgame:
                value += int(10 * (3.5 - _center(s)))
            else:
                value += (18 if rank == 0 and s % 8 in (0, 1, 2, 6, 7) else 0) - 12 * rank
        score += value if color == "w" else -value
    return score if pos.turn == "w" else -score


def _order(pos: Position, moves: list[Move]) -> list[Move]:
    board = pos.board

    def key(m: Move) -> int:
        victim = board[m.to]
        gain = VALUES[victim.upper()] * 10 - VALUES[board[m.frm].upper()] // 10 if victim != EMPTY else 0
        return -(gain + (800 if m.promo == "q" else 0))
    return sorted(moves, key=key)


class _Budget(Exception):
    pass


class Searcher:
    def __init__(self, max_nodes: int = 60_000, max_seconds: float = 2.0) -> None:
        self.nodes = 0
        self.max_nodes = max_nodes
        self.deadline = time.monotonic() + max_seconds

    def tick(self) -> None:
        self.nodes += 1
        if self.nodes > self.max_nodes or (self.nodes % 256 == 0 and time.monotonic() > self.deadline):
            raise _Budget

    def quiesce(self, pos: Position, alpha: int, beta: int, depth: int = 0) -> int:
        self.tick()
        stand = evaluate(pos)
        if stand >= beta:
            return beta
        alpha = max(alpha, stand)
        if depth >= 4:
            return alpha
        # captures only: a quiet promotion counted here would make "promote later" look as good as promoting now
        # (the player then postponed e8=Q forever - found by tests/test_chess_lichess.py)
        captures = [m for m in pos.legal_moves() if pos.board[m.to] != EMPTY and m.promo in (None, "q")]
        for move in _order(pos, captures):
            score = -self.quiesce(pos.push(move), -beta, -alpha, depth + 1)
            if score >= beta:
                return beta
            alpha = max(alpha, score)
        return alpha

    def negamax(self, pos: Position, depth: int, alpha: int, beta: int, ply: int) -> int:
        self.tick()
        moves = pos.legal_moves()
        if not moves:
            return -(MATE - ply) if pos.in_check() else 0
        if depth == 0:
            return self.quiesce(pos, alpha, beta)
        for move in _order(pos, moves):
            score = -self.negamax(pos.push(move), depth - 1, -beta, -alpha, ply + 1)
            if score >= beta:
                return beta
            alpha = max(alpha, score)
        return alpha


def best_move(pos: Position, *, max_depth: int = 3, max_nodes: int = 60_000, max_seconds: float = 2.0,
              queen_only: bool = True) -> Move | None:
    """The move to play (None when the game is over). Iterative deepening; the deepest finished depth wins."""
    moves = pos.legal_moves()
    if queen_only:  # the board UI is clicked with queen promotions only
        moves = [m for m in moves if m.promo in (None, "q")]
    if not moves:
        return None
    searcher = Searcher(max_nodes, max_seconds)
    best = _order(pos, moves)[0]
    for depth in range(1, max_depth + 1):
        try:
            alpha, choice = -MATE * 2, best
            for move in [best] + [m for m in _order(pos, moves) if m != best]:
                score = -searcher.negamax(pos.push(move), depth - 1, -MATE * 2, -alpha, 1)
                if score > alpha:
                    alpha, choice = score, move
            best = choice
            if alpha >= MATE - 100:
                break  # a forced mate was found
        except _Budget:
            break
    return best
