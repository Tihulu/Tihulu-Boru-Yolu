"""Read-only local observability console for Boru Core (ADR 0006).

Design references: OpenHawk's HawkEye TUI and LEO's ``leo tui``. This is the
opposite of an authorization surface: it **renders** the state Boru Core already
holds and can **change nothing**. It starts no provider call, widens no policy
axis, and releases no private data. Internal content (tokens, secrets, raw host
output) is redacted before it reaches this layer.

The console is split so the interesting logic is pure and testable:

* :func:`snapshot` - assemble a bounded, secret-free view of the running system;
* :func:`render` - format that view as text (used by tests and ``--once``);
* :func:`run` - the optional interactive loop (stdlib ``curses``), the only
  interactive piece, disabled by default and safe to skip on a headless host.

There is no third-party dependency and no network listener.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..errors import PolicyViolation

#: A rendered view is a small, bounded document.
MAX_TITLE = 64
MAX_NOTE = 160

_AXIS_KEYS: Tuple[Tuple[str, str], ...] = (
    ("optimization_mode", "optimization"),
    ("inference_scope", "inference"),
    ("execution_profile", "execution"),
    ("disclosure_policy", "disclosure"),
)


@dataclass(frozen=True)
class HarnessSnapshot:
    """A bounded, secret-free view of Boru Core for the console."""

    at: float
    axes: Tuple[Tuple[str, str], ...]
    workers: Tuple[Tuple[str, str], ...]
    budget: Tuple[Tuple[str, int], ...]
    queue: Tuple[Tuple[str, int], ...]
    ledger_tail: Tuple[Tuple[str, str], ...]
    notes: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "axes": [list(row) for row in self.axes],
            "workers": [list(row) for row in self.workers],
            "budget": [list(row) for row in self.budget],
            "queue": [list(row) for row in self.queue],
            "ledger_tail": [list(row) for row in self.ledger_tail],
            "notes": list(self.notes),
        }


def _axes(policy_state: Any) -> Tuple[Tuple[str, str], ...]:
    """Extract the four independent axes from a policy/state object."""
    axes: List[Tuple[str, str]] = []
    for key, label in _AXIS_KEYS:
        value = _read(policy_state, key)
        axes.append((label, "unset" if value is None else str(_truncate(value, MAX_NOTE))))
    return tuple(axes)


def _workers(registry: Any) -> Tuple[Tuple[str, str], ...]:
    """Extract worker/agent identity and state without any secret."""
    workers: List[Tuple[str, str]] = []
    for record in _iter(registry, "workers"):
        worker_id = _read(record, "worker_id") or _read(record, "id") or "?"
        state = _read(record, "state") or _read(record, "status") or "unknown"
        workers.append((str(_truncate(worker_id, MAX_TITLE)), str(_truncate(state, MAX_TITLE))))
    return tuple(workers)


def _budget(component: Any) -> Tuple[Tuple[str, int], ...]:
    """Extract bounded authorization and call budgets."""
    rows: List[Tuple[str, int]] = []
    used = _read(component, "authorization_count")
    if used is None:
        used = _read(component, "count")
    maximum = _read(component, "max_authorization_requests")
    if maximum is None:
        maximum = _read(component, "max_requests")
    if isinstance(used, int) and isinstance(maximum, int):
        rows.append(("authorization", int(used) if int(used) <= maximum else maximum))
        rows.append(("authorization_max", int(maximum)))
    return tuple(rows)


def _queue(scheduler: Any) -> Tuple[Tuple[str, int], ...]:
    """Extract bounded queue depth information from a scheduler."""
    rows: List[Tuple[str, int]] = []
    pending = _read(scheduler, "pending")
    if pending is None:
        pending = _read(scheduler, "queue_depth")
    running = _read(scheduler, "running")
    if isinstance(pending, int):
        rows.append(("pending", int(pending)))
    if isinstance(running, int):
        rows.append(("running", int(running)))
    return tuple(rows)


def _ledger_tail(ledger: Any, limit: int = 8) -> Tuple[Tuple[str, str], ...]:
    """Return a bounded, redacted tail of the rejection ledger."""
    entries = _iter(ledger, "entries")
    if not entries:
        entries = _iter(ledger, "records")
    tail: List[Tuple[str, str]] = []
    for entry in list(entries)[-limit:]:
        reason = _read(entry, "reason") or "?"
        tail.append((str(_truncate(reason, MAX_TITLE)), str(_truncate(int(time.time()), 20))))
    return tuple(tail)


def snapshot(policy_state: Any = None, registry: Any = None, component: Any = None,
             scheduler: Any = None, ledger: Any = None, now: Optional[float] = None) -> HarnessSnapshot:
    """Assemble a bounded, secret-free view of Boru Core.

    Every argument is optional and may be ``None`` (an empty view is valid);
    the function never raises for a missing field and never reads a secret. The
    result contains only bounded, redacted strings and small integers.
    """
    return HarnessSnapshot(
        at=time.time() if now is None else float(now),
        axes=_axes(policy_state),
        workers=_workers(registry),
        budget=_budget(component),
        queue=_queue(scheduler),
        ledger_tail=_ledger_tail(ledger),
        notes=("read-only; no authorization surface", "leaks no tokens or host output"),
    )


def snapshot_from_core(core: Any, now: Optional[float] = None) -> HarnessSnapshot:
    """Assemble a live view from a real ``BoruCore`` instance.

    This is the wiring that makes the console useful rather than decorative: it
    reads only public, bounded state that Boru Core already holds — the four
    policy axes, the configured providers (kind and ordinal only, never a
    credential or endpoint), the task/review queue depths, and the rejection
    ledger tail (reason only). It performs no dispatch, no provider call, no
    review and no network access, and it cannot change any state.
    """
    axes: List[Tuple[str, str]] = []
    policy = getattr(core, "policy", None)
    for key, label in _AXIS_KEYS:
        value = _read(policy, key)
        axes.append((label, "unset" if value is None else str(_truncate(value, MAX_NOTE))))

    workers: List[Tuple[str, str]] = []
    config = getattr(core, "config", None)
    providers = _read(config, "providers") or ()
    for index, provider in enumerate(list(providers)[:16]):
        kind = _read(provider, "kind") or "unknown"
        # Name by kind and ordinal only: never an endpoint, key-name or model id.
        workers.append(("{}-{}".format(str(_truncate(kind, 24)), index), "configured"))

    queue: List[Tuple[str, int]] = []
    store = getattr(core, "store", None)
    total = _read(store, "count")
    if callable(total):
        try:
            total = total()
        except Exception:
            total = None
    if isinstance(total, int):
        queue.append(("tasks_total", int(total)))
    queued = _read(store, "queued")
    if callable(queued):
        try:
            queued = queued(limit=64)
        except Exception:
            queued = None
    if isinstance(queued, (list, tuple)):
        queue.append(("awaiting_review", len(queued)))

    budget: List[Tuple[str, int]] = []
    audit_rows: List[Tuple[str, str]] = []
    ledger = getattr(core, "audit", None)
    count = _read(ledger, "count")
    if callable(count):
        try:
            count = count()
        except Exception:
            count = None
    if isinstance(count, int):
        budget.append(("ledger_denials", int(count)))

    recent = _read(ledger, "recent")
    if callable(recent):
        try:
            rows = list(recent(limit=8))[-8:]
        except Exception:
            rows = []
        for row in rows:
            reason = _read(row, "reason") or "?"
            # Reason only: the ledger is sanitized and carries no path, payload
            # or token, and this console redacts anything else defensively.
            audit_rows.append((str(_truncate(reason, MAX_TITLE)),
                               str(_truncate(int(time.time()), 20))))

    return HarnessSnapshot(
        at=time.time() if now is None else float(now),
        axes=tuple(axes),
        workers=tuple(workers),
        budget=tuple(budget),
        queue=tuple(queue),
        ledger_tail=tuple(audit_rows),
        notes=("read-only; no authorization surface", "leaks no tokens or host output"),
    )


def render(view: HarnessSnapshot) -> str:
    """Format a :class:`HarnessSnapshot` as plain text (loopback only)."""
    lines: List[str] = []
    lines.append("Boru Harness - read-only observability")
    lines.append("axes:")
    for label, value in view.axes:
        lines.append("  {:<14} {}".format(_truncate(label, 24), _truncate(value, 179)))
    if view.workers:
        lines.append("workers:")
        for worker_id, state in view.workers:
            lines.append("  {:<24} {}".format(_truncate(worker_id, 64), _truncate(state, 40)))
    if view.budget:
        lines.append("budget:")
        for name, value in view.budget:
            lines.append("  {:<20} {}".format(_truncate(name, 40), _truncate(value, 40)))
    if view.queue:
        lines.append("queue:")
        for name, value in view.queue:
            lines.append("  {:<20} {}".format(_truncate(name, 40), _truncate(value, 40)))
    if view.ledger_tail:
        lines.append("recent denials:")
        for reason, stamp in view.ledger_tail:
            # Every rendered value goes through the render-safe truncation, not
            # only the snapshot's own fields (D9).
            lines.append("  {:<24} {}".format(_truncate(reason, 64), _truncate(stamp, 40)))
    lines.append("notes: " + "; ".join(_truncate(note, 128) for note in view.notes))
    return "\n".join(lines)


#: The refresh interval is bounded so a caller cannot turn the console into a
#: hang or a busy loop.
MIN_INTERVAL_SECONDS = 0.25
MAX_INTERVAL_SECONDS = 60.0
DEFAULT_INTERVAL_SECONDS = 2.0


def _bounded_interval(interval: Any) -> float:
    """A bounded, finite refresh interval; anything else fails closed to typed."""
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise PolicyViolation("interval must be a number")
    if interval != interval or interval in (float("inf"), float("-inf")):
        raise PolicyViolation("interval must be finite")
    return min(MAX_INTERVAL_SECONDS, max(MIN_INTERVAL_SECONDS, float(interval)))


def run(view_factory, *, once: bool = False, interval: float = DEFAULT_INTERVAL_SECONDS) -> int:
    """Optional interactive loop. Disabled by default; ``once`` renders one frame.

    ``view_factory`` is a zero-arg callable returning a :class:`HarnessSnapshot`.
    The interactive path uses stdlib ``curses`` and is skipped gracefully on a
    headless host. It performs no I/O beyond the terminal and releases nothing.

    Bounded and fail-soft: ``interval`` is clamped, a failing ``view_factory``
    renders nothing for that frame instead of ending the session, and a terminal
    too small for the frame never raises out of the loop.
    """
    if not callable(view_factory):
        raise PolicyViolation("view_factory must be callable")
    delay = _bounded_interval(interval)

    def _frame() -> str:
        try:
            return render(view_factory())
        except Exception:
            # A bad frame must never end an owner's observability session.
            return "Boru Harness - view unavailable"

    if once:
        print(_frame())
        return 0
    try:
        import curses
    except Exception:
        print(_frame())
        return 0

    def _loop(stdscr):
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.nodelay(True)
        while True:
            stdscr.erase()
            text = _frame()
            cols = getattr(curses, "COLS", 0) or 0
            # Only the first line of the frame, clipped to the terminal width:
            # a multi-line frame written into a small window raises curses.error.
            line = text.splitlines()[0] if text else ""
            try:
                stdscr.addstr(0, 0, line[: cols - 1] if cols > 1 else "")
                stdscr.refresh()
            except Exception:
                # A resize or an undersized terminal must not end the session.
                pass
            try:
                key = stdscr.getch()
            except Exception:
                key = -1
            if key in (ord("q"), ord("Q")):
                break
            curses.napms(int(delay * 1000))

    try:
        curses.wrapper(_loop)
    except Exception:
        print(_frame())
    return 0


# --- bounded, defensive accessors (never a source of a secret) --------------

def _read(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _iter(obj: Any, key: str) -> Sequence[Any]:
    value = _read(obj, key)
    if callable(value):
        try:
            value = value()
        except Exception:
            return ()
    if isinstance(value, (list, tuple)):
        return value
    return ()


#: Characters that carry no rendering meaning and can redirect or relabel the
#: owner's terminal, or make two rendered values look identical (D9).
_UNSAFE_RENDER = frozenset(
    chr(code) for code in (0x00, 0x07, 0x08, 0x09, 0x0A, 0x0D, 0x1B, 0x7F, 0x200B, 0x200C,
                           0x200D, 0x2060, 0xFEFF, 0x202E, 0x202D)
)


def _truncate(value: Any, limit: int) -> str:
    """Bounded *and* render-safe text for the owner's console.

    A ledger reason used to be written verbatim, so a reason carrying terminal
    escape bytes relabelled the terminal title or cleared the screen, and a
    zero-width space made two reasons look identical (review finding D9).  The
    module's own contract is that internal content is redacted before it reaches
    this layer.
    """
    text = "".join((ch if ch not in _UNSAFE_RENDER else "?") for ch in str(value))
    return text if len(text) <= limit else text[: limit - 1] + "..."
