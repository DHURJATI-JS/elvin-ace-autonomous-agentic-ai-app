"""The live view's pacing (app/services/browser/stream.py, no I/O, the clock is passed in): every viewer gets the newest
frame when it is ready for one, frames it could not take are dropped, a slow viewer never slows a fast one, and the
picture gets lighter and better with the slowest viewer's speed."""

from __future__ import annotations

from app.services.browser.stream import BETTER_S, LEVELS, SLOW_S, STALL_S, WINDOW, Pacer


def run(pacer: Pacer, delays: dict[str, float], seconds: float, frame_every: float = 0.01) -> dict[str, list[int]]:
    """Feed a frame every ``frame_every`` seconds to viewers that draw each frame ``delays[sid]`` seconds after it was
    sent; returns the frames each one got."""
    got: dict[str, list[int]] = {sid: [] for sid in delays}
    acks: list[tuple[float, str, int]] = []
    now, seq = 0.0, 0
    while now < seconds:
        now = round(now + 0.001, 3)
        if round(now / frame_every, 6).is_integer():
            seq += 1
        for at, sid, n in [a for a in acks if a[0] <= now]:
            acks.remove((at, sid, n))
            pacer.drawn(sid, n, now)
        for v in pacer.due(seq, now):
            pacer.handed(v, seq, now)
            got[v.sid].append(seq)
            acks.append((now + delays[v.sid], v.sid, seq))
    return got


def test_a_fast_viewer_gets_the_configured_rate_and_always_the_newest_frame():
    pacer = Pacer(30)
    pacer.add("pc")
    got = run(pacer, {"pc": 0.01}, 2.0)["pc"]
    assert 55 <= len(got) <= 62 and got == sorted(set(got))
    assert got[-1] >= 195  # 200 frames came: it has (nearly) the last one, not the 60th


def test_a_slow_viewer_drops_frames_instead_of_queueing_them():
    pacer = Pacer(30)
    phone = pacer.add("phone")
    got = run(pacer, {"phone": 0.4}, 4.0)["phone"]
    assert len(got) <= 4.0 / 0.4 * WINDOW + WINDOW and phone.dropped > 300
    assert len(phone.on_way) <= WINDOW and got[-1] >= 400 - 45  # what it is sent last is as new as it can be


def test_a_slow_viewer_does_not_slow_a_fast_one():
    alone = Pacer(30)
    alone.add("pc")
    both = Pacer(30)
    both.add("pc")
    both.add("phone")
    fast = len(run(alone, {"pc": 0.01}, 2.0)["pc"])
    got = run(both, {"pc": 0.01, "phone": 0.5}, 2.0)
    assert abs(len(got["pc"]) - fast) <= 1 and len(got["phone"]) < fast / 4


def test_a_lost_frame_does_not_stop_the_view():
    pacer = Pacer(30)
    v = pacer.add("x")
    for seq, now in ((1, 0.0), (2, 0.05)):
        assert pacer.due(seq, now) == [v]
        pacer.handed(v, seq, now)
    assert pacer.due(3, 0.5) == [] and 0 < pacer.wake_in(3, 0.5) <= 1.0  # both still on their way
    assert pacer.due(3, STALL_S + 0.01) == [v]
    pacer.drawn("x", 99, 2.0)  # nonsense from a client is ignored
    pacer.drawn("nobody", 1, 2.0)
    assert v.on_way


def test_nothing_is_due_without_viewers_and_a_new_viewer_gets_the_picture_at_once():
    pacer = Pacer(30)
    assert pacer.due(5, 1.0) == [] and pacer.wake_in(5, 1.0) == 1.0 and pacer.idle()
    v = pacer.add("a")
    assert pacer.due(5, 1.0) == [v]
    pacer.handed(v, 5, 1.0)
    assert pacer.due(5, 9.0) == []  # no new frame: nothing is sent twice
    pacer.remove("a")
    assert pacer.due(6, 9.0) == []


def test_the_picture_gets_lighter_for_a_slow_viewer_and_better_again():
    pacer = Pacer(30)
    v = pacer.add("phone")
    v.lag = SLOW_S + 0.05
    assert pacer.adapt(1.0) and pacer.level == 1 and v.lag is None
    v.lag = SLOW_S + 0.05
    assert not pacer.adapt(1.5) and pacer.adapt(2.1) and pacer.level == 2  # judged again only after a moment
    v.lag = 0.03
    assert not pacer.adapt(4.0) and not pacer.adapt(4.0 + BETTER_S - 0.1)
    assert pacer.adapt(4.0 + BETTER_S) and pacer.level == 1
    v.lag = SLOW_S + 0.05  # that was too early: the next try waits twice as long
    assert pacer.adapt(8.5) and pacer.level == 2 and pacer.wait == 2 * BETTER_S
    for now in range(10, 30):
        v.lag = 9.0
        pacer.adapt(float(now))
    assert pacer.level == len(LEVELS) - 1


def test_one_fast_viewer_does_not_hide_a_slow_one():
    pacer = Pacer(30)
    pacer.add("pc").lag = 0.02
    pacer.add("phone").lag = 0.5
    assert pacer.adapt(2.0) and pacer.level == 1
