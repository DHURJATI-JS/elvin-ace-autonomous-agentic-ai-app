"""Pacing of the live view: which frame goes to which viewer, and how good the picture is. Pure logic - no I/O, the
clock is passed in - used by runtime.py's sender.

* Every viewer (a Socket.IO connection) has its own flow: it acknowledges the frames it has drawn, at most
  :data:`WINDOW` are on their way to it, and it is always given the NEWEST frame. Frames that came and went while it
  was busy are dropped, so a slow phone never builds up a backlog and never slows a fast viewer down.
* The time from handing a frame over until it is drawn (``lag``) tells how fast a viewer is. When the slowest one
  falls behind, the picture gets lighter (:data:`LEVELS`: JPEG quality, then size); when it has kept up for a while it
  gets better again, waiting longer after every time that was too early.
* Once the page stands still, one sharp full-size picture follows (:data:`STILL_S`).
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["LEVELS", "STILL_S", "Pacer", "Viewer"]

#: (share of the configured JPEG quality, share of the page's size), best first.
LEVELS = ((1.0, 1.0), (0.7, 1.0), (0.65, 0.75), (0.5, 0.5))
WINDOW = 2  # frames on their way to one viewer (the second one hides the network's round trip)
STALL_S = 1.5  # nothing acknowledged for this long: the frame is taken as lost and the newest one is sent
SLOW_S, QUICK_S = 0.18, 0.08  # lag at which the picture gets lighter / may get better again
STILL_S = 0.22  # no change for this long: the page stands still
SETTLE_S = 1.0  # a new level is judged after this long
BETTER_S, BETTER_MAX_S = 3.0, 60.0  # time without trouble before the picture gets better; doubled when that was wrong


@dataclass
class Viewer:
    sid: str
    seq: int = 0  # the newest frame handed over
    on_way: dict[int, float] = field(default_factory=dict)  # handed over, not drawn yet: seq -> when
    last: float = -1e9
    lag: float | None = None  # moving average, seconds
    dropped: int = 0  # frames it never got because a newer one was there


class Pacer:
    def __init__(self, fps: int) -> None:
        self.interval = 1.0 / max(1, fps)
        self.viewers: dict[str, Viewer] = {}
        self.level = 0
        self.level_at = -1e9
        self.improved_at = -1e9
        self.calm_since: float | None = None
        self.wait = BETTER_S

    def add(self, sid: str) -> Viewer:
        """A viewer opened the view (again): it starts with an empty flow and gets the next frame at once."""
        self.viewers[sid] = Viewer(sid)
        return self.viewers[sid]

    def remove(self, sid: str) -> None:
        self.viewers.pop(sid, None)

    def _blocked_until(self, v: Viewer) -> float:
        """When this viewer may get its next frame."""
        window = 1 if v.lag is not None and v.lag > SLOW_S else WINDOW
        if len(v.on_way) >= window:
            return min(v.on_way.values()) + STALL_S
        return v.last + self.interval

    def due(self, seq: int, now: float) -> list[Viewer]:
        """The viewers that should get frame ``seq`` (the newest) now."""
        return [v for v in self.viewers.values() if v.seq < seq and self._blocked_until(v) <= now + 1e-4]

    def handed(self, v: Viewer, seq: int, now: float) -> None:
        if v.seq:
            v.dropped += max(0, seq - v.seq - 1)
        v.on_way = {s: t for s, t in v.on_way.items() if now - t < STALL_S}
        v.on_way[seq] = now
        v.seq, v.last = seq, now

    def drawn(self, sid: str, seq: int, now: float) -> None:
        """The viewer drew frame ``seq`` (everything before it is settled too)."""
        v = self.viewers.get(sid)
        if v is None or seq > v.seq:
            return
        at = v.on_way.get(seq)
        v.on_way = {s: t for s, t in v.on_way.items() if s > seq}
        if at is not None:
            v.lag = now - at if v.lag is None else 0.7 * v.lag + 0.3 * (now - at)

    def wake_in(self, seq: int, now: float) -> float:
        """Seconds until something may be due (an acknowledgement or a new frame wakes the sender earlier)."""
        waits = [self._blocked_until(v) - now for v in self.viewers.values() if v.seq < seq]
        return max(0.001, min([*waits, 1.0]))

    def idle(self) -> bool:
        """Has everybody drawn everything that was sent?"""
        return all(not v.on_way for v in self.viewers.values())

    def adapt(self, now: float) -> bool:
        """Judge the level by the slowest viewer. True when it changed (the capture must be restarted)."""
        lags = [v.lag for v in self.viewers.values() if v.lag is not None]
        if not lags or now - self.level_at < SETTLE_S:
            return False
        worst = max(lags)
        if worst > SLOW_S and self.level < len(LEVELS) - 1:
            if now - self.improved_at < 2 * self.wait:
                self.wait = min(BETTER_MAX_S, self.wait * 2)  # it got better too early
            return self._set(self.level + 1, now)
        if worst < QUICK_S and self.level > 0:
            self.calm_since = now if self.calm_since is None else self.calm_since
            if now - self.calm_since >= self.wait:
                return self._set(self.level - 1, now)
        else:
            self.calm_since = None
        return False

    def _set(self, level: int, now: float) -> bool:
        if level < self.level:
            self.improved_at = now
        self.level, self.level_at, self.calm_since = level, now, None
        for v in self.viewers.values():
            v.lag = None  # measured anew at this level
        return True
