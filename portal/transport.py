"""Song position for the hub, from Music Assistant queue reports and the silent player.

The hub keeps its own anchor (local wall time at which the song was at zero) and
currently copies Music Assistant's elapsed time straight onto it. Two reports from
MA 2.10.14 make that wrong; this module is the rule that replaces that copy.
It does not talk to the network. The hub applies the :class:`View` it returns.

How the hub should call it
--------------------------

One :class:`Transport` per followed queue. ``follow="exact"`` when the silent
player is hearing that queue (a Sendspin position is the audio clock);
``follow="ease"`` for any other player, which is what ``_apply_queue`` does today
for a sub-second correction.

On every queue update and every ``queue_time`` event::

    view = transport.note_queue(
        time.time(),
        state=queue.get("state"),          # last known state for a time-only event
        elapsed=float(queue.get("elapsed_time") or 0),
        at=local_time_of_that_elapsed,      # to_local(elapsed_time_last_updated);
                                            # the receive time for a queue_time event
        item_id=(queue.get("current_item") or {}).get("queue_item_id"),
    )

When the followed queue is the silent player's, also forward its stream edge.
``SendspinPlayer.stream_edge`` is ``"start"``, ``"end"``, ``"clear"`` or
``"group"``, and ``stream_edge_at`` is when it happened::

    if player.stream_edge:
        view = transport.note_stream(player.stream_edge_at, player.stream_edge,
                                     player.group_state)

Then:

* ``view.showing`` false: the queue is stopped. Drop the track and the lyrics,
  as a state other than playing or paused does today.
* ``view.showing`` and not ``view.playing``: paused. Keep the track and the
  lyrics. Freeze at ``view.position``; do not extrapolate.
* ``view.playing``: set the anchor to ``view.anchor`` and extrapolate with
  ``now - anchor``. ``view.notify`` is false when nothing the engine must hear
  has changed.

``view.position`` is the song position at ``view.at``. While playing,
``view.anchor`` is ``view.at - view.position``.

What was measured (MA 2.10.14, silent lab player, 2026-11-30)
-------------------------------------------------------------

Seek. The queue update *before* ``stream/end`` carries the seek target as an
integer elapsed time (seek to 102 reported 102 at that instant). About 20 ms
after ``stream/end`` a second report carries the target plus the age of the
playback stretch that just ended (102 became 108.423 after a stretch of 6.421 s;
182 became 195.589; 35 became 38.571). About 300 ms later ``queue_time_updated``
carries the true position (102.252, 182.253, 35.252). There is no
``stream/clear`` on a seek: the player stream ends and a new one starts, and
the first chunk is stamped to play about 0.28 s after the target report. A
seek does not change the group state; it stays ``playing``.

Subtracting the stretch age from the inflated elapsed recovers the target
(108.423 - 6.421 = 102.002). The clock does that when the silent player's
previous ``stream/start`` is known, so the position is the target on the first
sample. With no stream to time the stretch, a non-integer jump is held at the
pre-seek extrapolation until the true report, and an integer target is taken
at once. A second sample in the next quarter second that is about a stretch
age *higher* than the target is dropped, which is the inflated one.

Pause. The group playback state becomes ``stopped`` (never ``paused``), and
``stream/end`` follows at once. The queue stays ``playing`` for about 0.8 s,
then ``idle``. The player object goes ``idle`` too. The current item stays,
and ``elapsed_time`` freezes (38.692, then the resume echo 38). A stop that
clears the queue removes the item. So idle, or a stopped group, with the item
still there is a pause; idle with no item is stopped.

A fresh item can also arrive with a bogus elapsed (4.404, then 0.252 a third
of a second later). A non-integer elapsed above a second at the first sight of
an item is held at 0 until a sample near the start arrives.
"""

from __future__ import annotations

from dataclasses import dataclass

# The inflated seek sample was 10 to 20 ms after stream/end. The true sample was 300 ms later.
_INFLATE_WINDOW = 0.12
# A real seek moves the song by far more than this. The resume echo moved it by 0.7 s.
_SEEK = 0.75
# Seek targets and the command echo are whole seconds. The inflated samples were not.
_INTEGER = 0.02
# elapsed - stretch_age landed within a few ms of the seek target.
_ON_TARGET = 0.05
# Drop a sample this far above a target we just accepted. The inflate was 3.5 s and up.
_OVERSHOOT = 1.0
_OVERSHOOT_WINDOW = 0.25
# A new item's bogus elapsed (4.4 s) was corrected within a third of a second.
_START_HOLD = 1.5


@dataclass(frozen=True)
class View:
    """What the hub should show for the followed queue."""

    showing: bool
    playing: bool
    position: float
    at: float
    anchor: float | None
    item_id: str | None
    snap: bool
    notify: bool


def ease_anchor(anchor: float | None, new_anchor: float, *, follow: str = "exact") -> tuple[float, bool]:
    """The anchor to keep, and whether the move is large enough to tell the engine.

    ``follow="exact"`` is the silent player's clock: take any correction past 2 ms.
    ``follow="ease"`` is every other player: take a third of a correction past 4 ms,
    which is the rule in the hub's ``_apply_queue``.
    """
    if anchor is None:
        return new_anchor, True
    diff = new_anchor - anchor
    if follow == "exact":
        if abs(diff) <= 0.002:
            return anchor, False
        return new_anchor, abs(diff) > 0.01
    if abs(diff) <= 0.004:
        return anchor, False
    return anchor + 0.3 * diff, abs(diff) > 0.05


class Transport:
    """Running decision for one queue. See the module docstring for the hub wiring."""

    def __init__(self, follow: str = "exact") -> None:
        if follow not in ("exact", "ease"):
            raise ValueError(f"follow must be 'exact' or 'ease', not {follow!r}")
        self.follow = follow
        self.group_state: str | None = None
        self.stretch_started: float | None = None
        self.boundary_at: float | None = None
        self._showing = False
        self._playing = False
        self._item: str | None = None
        self._anchor: float | None = None
        self._paused = 0.0
        self._at = 0.0
        self._seek_pos: float | None = None
        self._seek_at = 0.0
        self._seek_opened: float | None = None
        self._tentative: tuple[float, float, float] | None = None  # elapsed, at, received
        self._start_hold: tuple[float, float, float] | None = None
        self._signature: tuple | None = None

    def note_stream(self, now: float, kind: str, group_state: str | None = None) -> View:
        """A silent-player edge: ``start``, ``end``, ``clear``, or ``group``.

        ``group_state`` is the group's playback state (``playing``, ``paused``,
        ``stopped``). A seek is an end followed by a start with the group still
        playing. A pause is a group state of stopped, which this clock freezes.
        """
        if kind == "group":
            self.group_state = group_state
            if self._halted_by_group() and self._playing and self._anchor is not None:
                self._paused = now - self._anchor
                self._at = now
                self._playing = False
                self._drop_seek()
                return self._publish(True)
            return self._publish(False)
        if kind == "start":
            self.stretch_started = now
            return self._publish(False)
        if kind in ("end", "clear"):
            self.boundary_at = now
            if self._tentative:
                self._correct(self._tentative[0], self._tentative[1], now)
                self._tentative = None
            return self._publish(False)
        raise ValueError(f"unknown stream edge {kind!r}")

    def note_queue(self, now: float, *, state: str | None, elapsed: float | None,
                   at: float | None, item_id: str | None) -> View:
        """One queue document or one ``queue_time`` elapsed value."""
        elapsed = float(elapsed or 0.0)
        at = now if at is None else float(at)
        item = item_id or None
        if state is None:
            state = "playing" if self._playing else ("paused" if self._showing else "idle")

        if not item:
            return self._clear()
        if item != self._item:
            return self._new_item(now, state, elapsed, at, item)
        if self._start_hold:
            return self._continue_start(now, state, elapsed, at)
        if self._tentative:
            return self._continue_hold(now, elapsed, at)

        if self._should_pause(state):
            self._playing = False
            self._paused = elapsed
            self._at = at
            self._drop_seek()
            return self._publish(True)

        if self._playing and self._anchor is not None:
            expected = self._anchor_position(at)
            if self._seek_opened is not None and now - self._seek_opened < _OVERSHOOT_WINDOW:
                predicted = self._seek_pos + (at - self._seek_at) if self._seek_pos is not None else expected
                if elapsed > predicted + _OVERSHOOT:
                    return self._publish(False)  # the target-plus-stretch-age sample
            if self._inflated(elapsed, at, now):
                return self._publish(False)
            if abs(elapsed - expected) > _SEEK:
                if _near_integer(elapsed):
                    self._take(elapsed, at, arm=True)
                    return self._publish(True)
                self._tentative = (elapsed, at, now)
                return self._publish(False)  # hold the pre-seek extrapolation
        self._take(elapsed, at, arm=False)
        return self._publish(False)

    def view(self, now: float) -> View:
        """The decision extrapolated to ``now``, without consuming a new sample."""
        if self._playing and self._anchor is not None:
            self._at = now
        return self._publish(False)

    # -- steps ----------------------------------------------------------------
    def _new_item(self, now: float, state: str, elapsed: float, at: float, item: str) -> View:
        previous = self._item
        self._item = item
        self._showing = True
        self._drop_seek()
        self._tentative = None
        self._start_hold = None
        if state in ("idle", "paused", "stopped") or self._halted_by_group():
            self._playing = False
            self._paused = elapsed
            self._at = at
            self._anchor = None
            return self._publish(True)
        # Only a change from one item to another. The first report of a new item was
        # 4.404 s and then 0.252 s; joining a song already in progress is a real position.
        if previous and elapsed > 1.0 and not _near_integer(elapsed):
            # The first number on a fresh item can be several seconds off (4.404,
            # then 0.252). Hold the start until a sample near zero confirms it.
            self._start_hold = (elapsed, at, now)
            self._take(0.0, at, arm=False)
            if self.stretch_started is None:
                self.stretch_started = at
            return self._publish(True)
        self._take(elapsed, at, arm=False)
        if self.stretch_started is None or elapsed < 2.0:
            self.stretch_started = at - elapsed
        return self._publish(True)

    def _continue_hold(self, now: float, elapsed: float, at: float) -> View:
        """A non-integer jump is untrusted until the next sample confirms or corrects it."""
        held_elapsed, held_at, held_now = self._tentative or (elapsed, at, now)
        predicted = held_elapsed + (at - held_at)
        if elapsed < predicted - _SEEK:
            self._tentative = None
            self._take(elapsed, at, arm=True)
            return self._publish(True)
        if abs(elapsed - predicted) < 0.5 or now - held_now > _START_HOLD:
            self._tentative = None
            self._take(held_elapsed, held_at, arm=True)
            self._take(elapsed, at, arm=False)
            return self._publish(True)
        return self._publish(False)

    def _continue_start(self, now: float, state: str, elapsed: float, at: float) -> View:
        held_elapsed, held_at, held_now = self._start_hold or (elapsed, at, now)
        if state in ("idle", "paused", "stopped"):
            self._start_hold = None
            self._playing = False
            self._paused = elapsed
            self._at = at
            self._anchor = None
            return self._publish(True)
        if elapsed < 1.0 or _near_integer(elapsed):
            self._start_hold = None
            self._take(elapsed, at, arm=False)
            self.stretch_started = at - elapsed
            return self._publish(True)
        predicted = held_elapsed + (at - held_at)
        if abs(elapsed - predicted) < 0.5:
            self._start_hold = None
            self._take(elapsed, at, arm=False)
            self.stretch_started = held_at - held_elapsed
            return self._publish(True)
        if now - held_now > _START_HOLD:
            self._start_hold = None
            self._take(elapsed, at, arm=False)
            return self._publish(True)
        return self._publish(False)

    def _inflated(self, elapsed: float, at: float, now: float) -> bool:
        """True when this sample is the target plus the stretch age, and it was handled.

        When it is the first sample of the seek, the target is installed. When the
        target was already taken from the integer echo, the sample is dropped.
        """
        if self.stretch_started is None or self.boundary_at is None:
            return False
        if now - self.boundary_at > _INFLATE_WINDOW and at - self.boundary_at > _INFLATE_WINDOW:
            return False
        if _near_integer(elapsed):
            return False  # the command echo, or a later exact whole second
        age = at - self.stretch_started
        corrected = elapsed - age
        if age <= 0.4 or corrected < -0.05 or abs(corrected - round(corrected)) > _ON_TARGET:
            return False
        corrected = max(0.0, corrected)
        if self._seek_pos is not None and abs(corrected - (self._seek_pos + (at - self._seek_at))) < 0.5:
            return True
        self._take(corrected, at, arm=True)
        return True

    def _correct(self, elapsed: float, at: float, now: float) -> None:
        """Recover a seek target that was only held because the stream edge arrived second."""
        if self.stretch_started is None or _near_integer(elapsed):
            return
        age = at - self.stretch_started
        corrected = elapsed - age
        if age > 0.4 and corrected >= -0.05 and abs(corrected - round(corrected)) <= _ON_TARGET:
            self._take(max(0.0, corrected), at, arm=True)

    def _should_pause(self, state: str) -> bool:
        if not self._item:
            return False
        if state in ("paused", "idle", "stopped"):
            return True
        return bool(state == "playing" and self._halted_by_group())

    def _halted_by_group(self) -> bool:
        return self.group_state in ("paused", "stopped") and self._item is not None

    def _anchor_position(self, at: float) -> float:
        assert self._anchor is not None
        return at - self._anchor

    def _take(self, elapsed: float, at: float, *, arm: bool) -> None:
        new_anchor = at - elapsed
        if arm or not self._playing or self._anchor is None:
            self._anchor = new_anchor
        else:
            self._anchor, _send = ease_anchor(self._anchor, new_anchor, follow=self.follow)
        self._playing = True
        self._showing = True
        self._paused = elapsed
        self._at = at
        if arm:
            self._seek_pos = elapsed
            self._seek_at = at
            self._seek_opened = at
            self._tentative = None

    def _drop_seek(self) -> None:
        self._seek_pos = None
        self._seek_opened = None
        self._tentative = None

    def _clear(self) -> View:
        self._showing = False
        self._playing = False
        self._item = None
        self._anchor = None
        self._paused = 0.0
        self._start_hold = None
        self._drop_seek()
        return self._publish(True)

    def _publish(self, snap: bool) -> View:
        if self._playing and self._anchor is not None:
            position = self._at - self._anchor
            anchor: float | None = self._anchor
        else:
            position = self._paused
            anchor = None
        signature = (
            self._showing, self._playing, self._item,
            None if anchor is None else round(anchor, 4),
            None if self._playing else round(position, 4),
        )
        notify = signature != self._signature
        self._signature = signature
        return View(self._showing, self._playing, position, self._at, anchor, self._item, snap and notify, notify)


def _near_integer(value: float) -> bool:
    return abs(value - round(value)) < _INTEGER
