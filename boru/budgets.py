"""Token/cost budgets, cooldowns and context compaction (P3 slice).

Two rules are enforced honestly:

* estimates are **labelled estimates**. Boru never claims an exact count it
  cannot observe, and never reports an observation that did not happen;
* a hard ceiling is checked *before* dispatch when possible and rechecked
  against actually reported usage afterwards. Exceeding a ceiling holds the
  task; it never triggers a wider permission or a silent extra call.

The compactor is a deterministic heuristic, not a semantic summarizer: it keeps
the system instruction and the most recent turns inside a bounded character
budget and reports what it dropped.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import ContractError, PolicyViolation
from .policy import bounded_number
from .providers.base import ChatMessage

#: Deterministic character heuristic used only for bounded estimates.
CHARS_PER_TOKEN = 4
#: In-flight reservations are bounded: a long-lived process must not accumulate
#: them, and a reservation past its window is refused rather than remembered.
MAX_RESERVATIONS = 1024
#: A ceiling is an upper *and* a lower bound: a budget of 10**308 tokens is not
#: a ceiling, and ``10**400`` used to crash with a bare OverflowError instead
#: of a typed refusal (review finding D5).
MAX_TOKEN_CEILING = 10 ** 12
MAX_COST_CEILING_USD = 10.0 ** 9
#: Cooldown state is bounded like every other map in Boru Core (finding D8).
MAX_COOLDOWNS = 1024
#: The same cost ceiling the Policy uses, so a recorded cost is bounded by the
#: same magnitude a configured ceiling can name.
MAX_COST_BUDGET_USD = 10.0 ** 9


def estimate_tokens(text: str) -> int:
    """Bounded estimate; labelled ESTIMATE at every call site."""
    if not isinstance(text, str):
        raise PolicyViolation("text must be a string")
    return max(1, len(text) // CHARS_PER_TOKEN)


def estimate_message_tokens(messages: Sequence[ChatMessage]) -> int:
    """Estimate the input size of a bounded conversation."""
    total = 0
    for message in messages:
        total += 4  # per-message framing overhead estimate
        total += len(message.content) // CHARS_PER_TOKEN
    return max(1, total)


@dataclass(frozen=True)
class Budget:
    """Optional hard ceilings. ``None`` means the owner set no ceiling."""

    max_input_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_total_tokens: Optional[int] = None
    max_cost_usd: Optional[float] = None

    def validate(self) -> List[str]:
        errors: List[str] = []
        for name in ("max_input_tokens", "max_output_tokens", "max_total_tokens"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                      or not 1 <= value <= MAX_TOKEN_CEILING):
                errors.append(name + " must be a positive integer at most "
                              + str(MAX_TOKEN_CEILING))
        if self.max_cost_usd is not None:
            # Positive *and* bounded, and bounded *before* conversion: a huge
            # int used to raise a bare OverflowError out of the validation gate
            # because ``math.isfinite`` was called on it first (review finding
            # D5, the same fail-open crash the typed-contract review found).
            if isinstance(self.max_cost_usd, bool) or not isinstance(self.max_cost_usd, (int, float)):
                errors.append("max_cost_usd must be a positive number at most "
                              + str(MAX_COST_CEILING_USD))
            elif not 0 < self.max_cost_usd <= MAX_COST_CEILING_USD \
                    or not math.isfinite(float(self.max_cost_usd)):
                errors.append("max_cost_usd must be a positive number at most "
                              + str(MAX_COST_CEILING_USD))
        if self.max_input_tokens and self.max_total_tokens and self.max_total_tokens < self.max_input_tokens:
            errors.append("max_total_tokens must cover max_input_tokens")
        if self.max_output_tokens and self.max_total_tokens and self.max_total_tokens < self.max_output_tokens:
            errors.append("max_total_tokens must cover max_output_tokens")
        return errors

    def assert_valid(self) -> None:
        errors = self.validate()
        if errors:
            raise PolicyViolation("; ".join(sorted(set(errors))))


@dataclass
class BudgetLedger:
    """Per-task reservation and recorded usage, in this process."""

    ceiling: Budget = field(default_factory=Budget)

    def __post_init__(self) -> None:
        # D6: ``BudgetLedger(ceiling=None)`` used to survive construction and
        # then crash with AttributeError on the first reserve.  A ledger with
        # no ceiling is not a thing, so it is refused at construction.
        if not isinstance(self.ceiling, Budget):
            raise PolicyViolation("ceiling must be a Budget")
        self.ceiling.assert_valid()
    #: Cumulative spend per task id, which survives ``release`` so a ceiling
    #: cannot be reset by releasing and re-reserving (review finding D3).
    _spent: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _reserved: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def reserve(self, task_id: str, *, estimated_input: int, requested_output: int,
                ceiling: Optional[Budget] = None) -> Tuple[bool, str]:
        label = _bounded_id(task_id)
        if isinstance(estimated_input, bool) or not isinstance(estimated_input, int) or estimated_input < 0:
            raise PolicyViolation("estimated_input must be a non-negative integer")
        if isinstance(requested_output, bool) or not isinstance(requested_output, int) or requested_output < 1:
            raise PolicyViolation("requested_output must be a positive integer")
        # An explicit ``ceiling=None`` legitimately means "use this ledger's
        # own ceiling"; the ledger's own ceiling must itself never be None,
        # which is enforced in __post_init__ (review finding D6).
        if ceiling is None:
            ceiling = self.ceiling
        if not isinstance(ceiling, Budget):
            raise PolicyViolation("ceiling must be a Budget")
        ceiling.assert_valid()
        # D3: spend is monotonic.  Releasing a reservation used to drop the
        # recorded spend with it, so a task that blew its ceiling could simply
        # be released and re-reserved at a clean one.  The cumulative figure
        # survives release and is re-checked here.
        spent = self._spent.get(label)
        if spent is not None:
            if ceiling.max_total_tokens and spent["total"] > ceiling.max_total_tokens:
                return False, "observed_total_over_ceiling"
            if ceiling.max_cost_usd and spent["cost"] > ceiling.max_cost_usd:
                return False, "cost_over_ceiling"
        while len(self._reserved) >= MAX_RESERVATIONS:
            # drop the oldest reservation: its usage was recorded or its task
            # is long finished, and a stale record must not outlive the window
            stale = next(iter(self._reserved))
            self._reserved.pop(stale, None)
        self._reserved[label] = {
            "estimated_input": estimated_input,
            "requested_output": requested_output,
            "observed_total": None,
            "observed_cost": None,
            "ceiling": ceiling,
        }
        if ceiling.max_input_tokens and estimated_input > ceiling.max_input_tokens:
            return False, "estimated_input_over_ceiling"
        if ceiling.max_total_tokens and estimated_input + requested_output > ceiling.max_total_tokens:
            return False, "estimated_total_over_ceiling"
        return True, ""

    def record(self, task_id: str, usage: Optional[Mapping[str, int]],
               cost_usd: Optional[float] = None) -> Tuple[bool, str]:
        """Recheck ceilings against actually reported usage.

        Usage **accumulates**: five reports of 99 tokens under a 100-token
        ceiling are five refusals, not one.  Each call used to overwrite the
        previous figure, which made a ceiling that any caller could satisfy
        repeatedly bound nothing (review finding D2).
        """
        label = _bounded_id(task_id)
        entry = self._reserved.get(label)
        if entry is None:
            raise PolicyViolation("task has no reservation")
        ceiling = entry.get("ceiling")
        if ceiling is None:
            ceiling = self.ceiling
        # D7: an int/str/None-valued usage object used to reach ``.get`` and
        # raise an untyped AttributeError, and a ``None`` *value* used to reach
        # a comparison and raise an untyped TypeError.
        if usage is not None and not isinstance(usage, Mapping):
            raise PolicyViolation("usage must be a mapping of token counts")
        if usage is not None:
            # D7: an unknown usage key used to be ignored.  ChatReply already
            # refuses one ("unknown usage key"), so the ledger must agree with
            # the provider contract rather than silently dropping it.
            unknown = sorted(set(usage) - {"input_tokens", "output_tokens", "total_tokens"})
            if unknown:
                raise PolicyViolation("unknown usage key: " + ", ".join(unknown))
        # An empty mapping is *not* a malformed report: a ChatReply that records
        # no usage keys legitimately produces one, and refusing it would break
        # the shipped path.  ``None`` means "no usage on this call"; a
        # non-mapping ``usage`` is refused below (review finding D7).
        total = 0
        if usage:
            # D7: a recorded key whose value is ``None`` used to be skipped and
            # then assigned straight into the total, raising an untyped
            # TypeError.  A key that is present must carry a valid count.
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                if key not in usage:
                    continue
                value = usage[key]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise PolicyViolation("usage values must be non-negative integers")
            if "total_tokens" in usage:
                total = usage["total_tokens"]
            else:
                total = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
        reported_cost = None
        if cost_usd is not None:
            # D5: a negative cost is a *credit* that offsets other spend.
            try:
                bounded_number(cost_usd, "cost_usd", 0.0, MAX_COST_BUDGET_USD)
            except ContractError:
                raise PolicyViolation("cost_usd must be a non-negative finite number") from None
                raise PolicyViolation("cost_usd must be a non-negative finite number")
            reported_cost = float(cost_usd)
        previous_total = entry.get("observed_total") or 0
        previous_cost = entry.get("observed_cost") or 0.0
        new_total = previous_total + total
        new_cost = previous_cost + (reported_cost if reported_cost is not None else 0.0)
        entry["observed_total"] = new_total
        entry["observed_cost"] = new_cost
        spent = self._spent.setdefault(label, {"total": 0, "cost": 0.0})
        spent["total"] = max(spent["total"], new_total)
        spent["cost"] = max(spent["cost"], new_cost)
        if ceiling.max_total_tokens and new_total > ceiling.max_total_tokens:
            return False, "observed_total_over_ceiling"
        if ceiling.max_input_tokens and usage is not None \
                and usage.get("input_tokens") is not None \
                and previous_total + usage["input_tokens"] > ceiling.max_input_tokens:
            return False, "observed_input_over_ceiling"
        if ceiling.max_output_tokens and usage is not None \
                and usage.get("output_tokens") is not None \
                and previous_total + usage["output_tokens"] > ceiling.max_output_tokens:
            return False, "observed_output_over_ceiling"
        if ceiling.max_cost_usd and new_cost > ceiling.max_cost_usd:
            return False, "cost_over_ceiling"
        return True, ""

    def release(self, task_id: str) -> None:
        """Drop one task's reservation once its usage is recorded (idempotent).

        The *cumulative* spend outlives the reservation: releasing used to
        discard the recorded spend with it, so a task that exceeded its ceiling
        could be released and re-reserved at a clean one (review finding D3).
        """
        label = _bounded_id(task_id)
        entry = self._reserved.pop(label, None)
        if entry is not None:
            spent = self._spent.setdefault(label, {"total": 0, "cost": 0.0})
            spent["total"] = max(spent["total"], entry.get("observed_total") or 0)
            spent["cost"] = max(spent["cost"], entry.get("observed_cost") or 0.0)
            while len(self._spent) > MAX_RESERVATIONS:
                self._spent.pop(next(iter(self._spent)), None)

    def observed(self, task_id: str) -> Dict[str, Any]:
        entry = self._reserved.get(_bounded_id(task_id))
        if entry is None:
            raise PolicyViolation("task has no reservation")
        return dict(entry)


class CooldownTracker:
    """Bounded provider/model cooldowns after transient failures."""

    def __init__(self, seconds: float = 60.0) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= 3600:
            raise PolicyViolation("cooldown seconds must be 1..3600")
        self.seconds = float(seconds)
        self._until: Dict[Tuple[str, str], float] = {}

    def _key(self, provider: str, model_id: str) -> Tuple[str, str]:
        # D8: the key is validated like every other identifier here.  A
        # 200 000-character key and a ``None`` provider were both stored, and
        # ``active()`` sorted over an unbounded map on every call.
        for name, value in (("provider", provider), ("model_id", model_id)):
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise PolicyViolation(name + " must be a bounded non-empty string")
        return (provider, model_id)

    def cool(self, provider: str, model_id: str, *, now: Optional[float] = None, seconds: Optional[float] = None) -> None:
        import time

        key = self._key(provider, model_id)
        stamp = time.time() if now is None else now
        try:
            stamp = bounded_number(stamp, "now", 1.0, 4.0 ** 31)
        except ContractError:
            raise PolicyViolation("now must be a finite timestamp") from None
        duration = self.seconds if seconds is None else seconds
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 1 <= duration <= 3600:
            raise PolicyViolation("cooldown seconds must be 1..3600")
        # The map is bounded like every other one in this module: expired
        # entries are dropped as new ones arrive, and a flood cannot grow it
        # without limit (review finding D8).
        self._prune(stamp)
        self._until[key] = stamp + float(duration)

    def _prune(self, stamp: float) -> None:
        for key in [k for k, until in self._until.items() if until <= stamp]:
            self._until.pop(key, None)
        while len(self._until) >= MAX_COOLDOWNS:
            self._until.pop(next(iter(self._until)), None)

    def available(self, provider: str, model_id: str, *, now: Optional[float] = None) -> bool:
        import time

        stamp = time.time() if now is None else now
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
            raise PolicyViolation("now must be a finite timestamp")
        return stamp >= self._until.get((provider, model_id), 0.0)

    def active(self, *, now: Optional[float] = None) -> List[Tuple[str, str]]:
        import time

        stamp = time.time() if now is None else now
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
            raise PolicyViolation("now must be a finite timestamp")
        self._prune(stamp)
        return sorted(key for key, until in self._until.items() if until > stamp)


@dataclass(frozen=True)
class CompactionResult:
    messages: Tuple[ChatMessage, ...]
    dropped_turns: int
    estimated_input_tokens: int
    note: str = "heuristic_bound_not_semantic"


def compact(messages: Sequence[ChatMessage], *, max_chars: int, keep_last: int = 2) -> CompactionResult:
    """Deterministically bound a conversation.

    The system instruction and the most recent ``keep_last`` turns are always
    kept; older turns are dropped oldest first and counted. This is a heuristic
    bound, not a semantic summary.
    """
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 256 <= max_chars <= 1 << 20:
        raise PolicyViolation("max_chars must be 256..1048576")
    if isinstance(keep_last, bool) or not isinstance(keep_last, int) or not 1 <= keep_last <= 16:
        raise PolicyViolation("keep_last must be 1..16")
    ordered = list(messages)
    system = [m for m in ordered if m.role == "system"]
    rest = [m for m in ordered if m.role != "system"]
    kept: List[ChatMessage] = system[:1]
    used = sum(len(m.content) for m in kept)
    tail = rest[-keep_last:] if keep_last else []
    for message in tail:
        if used + len(message.content) > max_chars:
            raise PolicyViolation("even the most recent turns exceed the bound")
        kept.append(message)
        used += len(message.content)
    dropped = 0
    for message in reversed(rest[: len(rest) - len(tail)]):
        if used + len(message.content) <= max_chars:
            kept.insert(len(kept) - len(tail), message)
            used += len(message.content)
        else:
            dropped += 1
    kept.sort(key=lambda m: 0 if m.role == "system" else 1)
    return CompactionResult(messages=tuple(kept), dropped_turns=dropped,
                             estimated_input_tokens=estimate_message_tokens(kept))


def _bounded_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise PolicyViolation("task id must be a bounded non-empty string")
    return value
