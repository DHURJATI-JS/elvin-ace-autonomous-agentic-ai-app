"""Elvin's own chess move generator and player (app/services/chess/engine.py, MIT - no third-party chess code):
perft counts of the standard test positions, special moves (castling rules, en passant, promotions), SAN in and
out, game ends, and the player only ever choosing legal moves (it also finds a mate in one)."""

from __future__ import annotations

import random

import pytest

from app.services.chess.engine import START_FEN, Move, Position, best_move, parse_square, perft, replay

KIWIPETE = "r3k2r/p1ppqpb1/bn2pnp1/3PN3/1p2P3/2N2Q1p/PPPBBPPP/R3K2R w KQkq - 0 1"


@pytest.mark.parametrize("fen,counts", [
    (START_FEN, [20, 400, 8902]),
    (KIWIPETE, [48, 2039]),
    ("8/2p5/3p4/KP5r/1R3p1k/8/4P1P1/8 w - - 0 1", [14, 191, 2812]),
    ("r3k2r/Pppp1ppp/1b3nbN/nP6/BBP1P3/q4N2/Pp1P2PP/R2Q1RK1 w kq - 0 1", [6, 264, 9467]),
    ("rnbq1k1r/pp1Pbppp/2p5/8/2B5/8/PPP1NnPP/RNBQK2R w KQ - 1 8", [44, 1486]),
    ("r4rk1/1pp1qppp/p1np1n2/2b1p1B1/2B1P1b1/P1NP1N2/1PP1QPPP/R4RK1 w - - 0 10", [46, 2079]),
])
def test_perft_matches_the_reference_counts(fen, counts):
    pos = Position.from_fen(fen)
    assert [perft(pos, depth) for depth in range(1, len(counts) + 1)] == counts


def test_fen_round_trip_and_bad_fens():
    for fen in (START_FEN, KIWIPETE, "8/8/8/8/8/8/8/K6k b - - 12 80"):
        assert Position.from_fen(fen).fen() == fen
    for bad in ("", "8/8/8 w - -", "rnbqkbnr/pppppppp/9/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
                "rnbqkbnr/ppppxppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"):
        with pytest.raises(ValueError):
            Position.from_fen(bad)


def test_castling_rules():
    pos = Position.from_fen("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    sans = {pos.san(m) for m in pos.legal_moves()}
    assert {"O-O", "O-O-O"} <= sans
    attacked = Position.from_fen("r3k2r/8/8/8/8/8/5r2/R3K2R w KQkq - 0 1")  # f1 attacked: no short castling
    assert "O-O" not in {attacked.san(m) for m in attacked.legal_moves()}
    in_check = Position.from_fen("r3k2r/8/8/8/8/8/4r3/R3K2R w KQkq - 0 1")
    assert not any(abs(m.to - m.frm) == 2 and m.frm == 4 for m in in_check.legal_moves())
    after = pos.push(pos.parse_san("Rh2"))  # the rook moved: that castling right is gone for good
    assert after.castling == "Qkq"
    after = Position.from_fen("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1").push(Position.from_fen(
        "r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1").parse_san("O-O"))
    assert after.board[parse_square("g1")] == "K" and after.board[parse_square("f1")] == "R" and after.castling == "kq"


def test_en_passant_and_promotion():
    pos = replay(["e4", "a6", "e5", "d5"])
    move = pos.parse_san("exd6")
    assert pos.san(move) == "exd6" and pos.ep == parse_square("d6")
    after = pos.push(move)
    assert after.board[parse_square("d5")] == "." and after.board[parse_square("d6")] == "P"
    promo = Position.from_fen("8/4P3/8/8/8/8/k7/4K3 w - - 0 1")
    assert sorted(m.promo for m in promo.legal_moves() if m.frm == parse_square("e7")) == ["b", "n", "q", "r"]
    queen = promo.parse_san("e8=Q")
    assert promo.san(queen) == "e8=Q" and promo.push(queen).board[parse_square("e8")] == "Q"
    assert promo.parse_san("e8Q") == queen  # loose SAN is understood too


def test_san_disambiguation_checks_and_mate():
    pos = Position.from_fen("4k3/8/8/8/8/5N2/8/1N2K3 w - - 0 1")
    assert {pos.san(m) for m in pos.legal_moves() if m.to == parse_square("d2") and pos.board[m.frm] == "N"} == \
        {"Nbd2", "Nfd2"}
    rooks = Position.from_fen("4k3/8/8/8/R7/8/8/R3K3 w - - 0 1")
    assert {rooks.san(m) for m in rooks.legal_moves() if m.to == parse_square("a2")} == {"R1a2", "R4a2"}
    scholar = replay(["e4", "e5", "Qh5", "Nc6", "Bc4", "Nf6"])
    mate = scholar.parse_san("Qxf7#")
    assert scholar.san(mate) == "Qxf7#"
    final = scholar.push(mate)
    assert final.outcome() == "checkmate" and final.legal_moves() == []
    assert Position.from_fen("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1").outcome() == "stalemate"
    assert Position.from_fen("8/8/8/8/8/8/8/K5Bk w - - 0 1").outcome() == "insufficient material"
    with pytest.raises(ValueError):
        Position.from_fen(START_FEN).parse_san("e5")


def test_the_player_finds_mate_in_one_and_takes_a_free_queen():
    pos = replay(["e4", "e5", "Qh5", "Nc6", "Bc4", "Nf6"])
    assert pos.san(best_move(pos, max_seconds=5)) == "Qxf7#"
    free = Position.from_fen("4k3/8/8/3q4/8/8/8/3RK3 w - - 0 1")
    assert free.san(best_move(free, max_seconds=5)) == "Rxd5"
    assert best_move(Position.from_fen("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")) is None  # stalemate: nothing to play


def test_the_player_only_ever_chooses_legal_moves():
    rng = random.Random(7)
    pos = Position.from_fen()
    seen = 0
    for _ply in range(60):
        legal = pos.legal_moves()
        if not legal:
            break
        choice = best_move(pos, max_depth=2, max_nodes=3000, max_seconds=0.5) if _ply % 3 == 0 else \
            rng.choice(legal)
        assert choice in legal
        if choice.promo:
            assert choice.promo == "q" or _ply % 3 != 0  # the board UI is clicked with queens only
        pos = pos.push(choice)
        seen += 1
    assert seen >= 10


def test_moves_and_uci():
    pos = Position.from_fen()
    assert pos.parse_uci("e2e4") == Move(parse_square("e2"), parse_square("e4"))
    assert Move(12, 28).uci() == "e2e4"
    with pytest.raises(ValueError):
        pos.parse_uci("e2e5")
