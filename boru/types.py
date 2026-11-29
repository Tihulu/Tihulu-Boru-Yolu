"""Versioned typed contracts for Boru Core tasks and results.

``TaskEnvelope`` and ``AgentResult`` are the only currency exchanged between
the scheduler, providers and optional adapters.  Both directions reject
unknown keys so a private host field can never be smuggled through a well
meaning adapter, and ``AgentResult`` refuses keys that would carry raw private
host state (raw stdout, environment, paths, credentials) across a boundary.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence, Tuple

from .errors import ContractError
from .policy import (
    CLOUD_SHELL_PROFILES,
    bounded_number,
    LOCAL_PROVIDERS,
    DISCLOSURE_LEVELS,
    EXECUTION_PROFILES,
    INFERENCE_SCOPES,
    OPTIMIZATION_MODES,
    DISCLOSURE_POLICIES,
)

SCHEMA_VERSION = 1
#: Identifier-shaped envelope fields are bounded so a hostile task file cannot
#: push an unbounded string into the queue, the log or the store (finding D7).
MAX_ENVELOPE_ID_CHARS = 128
MAX_ENVELOPE_GOAL_CHARS = 4096
MAX_ENVELOPE_PRIORITY = 1000
MAX_ENVELOPE_PARALLEL = 64
MAX_ENVELOPE_ATTEMPTS = 16
MAX_ENVELOPE_REVISION = 1000
#: The default result-field budget a caller passes when it has no policy value.
DEFAULT_MAX_RESULT_FIELDS = 4
#: A single attempt cannot run for more than a year of wall clock: a bounded
#: duration keeps an absurd value out of the log and the budget ledger.
MAX_DURATION_MS = 365 * 24 * 3600 * 1000
#: Budget ceilings: a task cannot declare an astronomical spend limit that no
#: real run could ever justify.
MAX_TOKEN_BUDGET = 10 ** 9
MAX_COST_BUDGET_USD = 10.0 ** 6
#: A task's spend floor: a budget may legitimately be a fraction of a cent.
MIN_COST_BUDGET_USD = 1e-6
#: Typed payloads are shallow and small: depth, keys and values are bounded so
#: a nested structure cannot smuggle unbounded or private content through.
MAX_RESULT_DEPTH = 2
MAX_PAYLOAD_KEYS = 32
MAX_PAYLOAD_STRING_CHARS = 512
MAX_PAYLOAD_INT = 10 ** 12
#: An envelope's own payload is bounded the same way its result is: a bounded
#: message list, bounded roles and content, and no other keys.
MAX_ENVELOPE_MESSAGES = 64
MAX_ENVELOPE_CONTENT_CHARS = 32 * 1024
ENVELOPE_ROLES = ("system", "user", "assistant")
EVIDENCE_CLASSES: Tuple[str, ...] = ("direct", "user_reported", "simulated", "unknown")
COMPLEXITY_LEVELS: Tuple[str, ...] = ("simple", "medium", "difficult")
RESULT_STATUSES: Tuple[str, ...] = ("completed", "failed", "cancelled", "timeout")

# Keys that may never appear inside a typed result: each one would carry
# private host state across a trust boundary (ADR-0004 / Privacy Bridge).
FORBIDDEN_RESULT_KEYS = frozenset(
    {
        "raw_stdout",
        "raw_stderr",
        "raw_output",
        "raw_log",
        "raw_traceback",
        "environment",
        "env",
        "home_path",
        "home_directory",
        "username",
        "user_home",
        "api_key",
        "token",
        "credential",
        "secrets",
        "file_contents",
        "directory_listing",
        "process_list",
        "device_list",
        # Documented confusable spellings of the same private facts. Naming
        # them explicitly is what makes the normalising comparison in
        # ``_is_private_key`` able to refuse ``access_token`` or
        # ``credential_store`` rather than accept them as ordinary keys.
        "access_token",
        "auth_token",
        "bearer_token",
        "api_secret",
        "secret",
        "credentials",
        "credential_store",
        "environment_variables",
        "environment_variable",
        "env_vars",
        "home_directory_path",
        "home_directory_paths",
        "file_contents_list",
        "file_content",
        "file_paths",
        "stdout",
        "stderr",
        "output",
        "log",
        "logs",
        "traceback",
        "command_output",
        "shell_output",
    }
)


def _names(cls) -> Tuple[str, ...]:
    return tuple(f.name for f in fields(cls))


def _envelope_payload_error(payload: Any) -> Optional[str]:
    """Bound an envelope's payload before it can reach the durable store.

    The message list, the roles and the content are bounded, and no other key
    is accepted: an unbounded payload is a denial of service the owner did not
    ask for, and a result is already held to exactly this kind of bound.
    """
    if not isinstance(payload, Mapping):
        return "payload must be an object"
    unknown = sorted(set(payload) - {"messages"})
    if unknown:
        return "payload carries unexpected keys: " + ", ".join(unknown)
    if not payload:
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or len(messages) > MAX_ENVELOPE_MESSAGES:
        return "messages must be a bounded list"
    for turn in messages:
        if not isinstance(turn, Mapping):
            return "a message must be an object"
        if sorted(set(turn) - {"role", "content"}):
            return "a message carries unexpected fields"
        role, content = turn.get("role"), turn.get("content")
        if role not in ENVELOPE_ROLES:
            return "unknown message role"
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_ENVELOPE_CONTENT_CHARS:
            return "message content must be a bounded non-empty string"
    return None


#: Characters that carry no identity meaning and are used to launder a key
#: past an exact-match comparison: ASCII whitespace, NUL and the common
#: zero-width / BOM / RTL-override code points.  Each becomes a separator so
#: that deleting one cannot fuse two innocent halves into a new name.
_LAUNDERING_CHARS = frozenset({chr(0x20), chr(0x9), chr(0xa), chr(0xd), chr(0x0), chr(0x200b), chr(0x200c), chr(0x200d), chr(0xfeff), chr(0x202e), chr(0x2060)})


def _normalise_key(key: str) -> str:
    """Fold a key to the spelling its author would write without tricks.

    Laundering characters become separators, runs of separators collapse,
    outer separators are dropped and the result is casefolded.  A trailing
    space, a zero-width space inside a name and a trailing NUL therefore all
    fold onto the plain lowercase spelling (finding D2).
    """
    folded = "".join(("_" if ch in _LAUNDERING_CHARS else ch) for ch in key)
    parts = [part for part in folded.casefold().split("_") if part]
    return "_".join(parts)


def _is_private_key(key: str) -> bool:
    """True when *key* names private host state, however it is spelled."""
    return _normalise_key(key) in FORBIDDEN_RESULT_KEYS


def _payload_error(value: Any, depth: int = 0) -> Optional[str]:
    """Reject anything that is not bounded, typed and free of private keys.

    The forbidden key check is recursive: nesting a private field inside an
    innocent key does not launder it.
    """
    if depth > MAX_RESULT_DEPTH:
        return "payload is nested too deeply"
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        # Bound the magnitude first and compare before converting: math.isfinite
        # raises OverflowError on an int too large for a float, and a crash here
        # would fail the whole payload gate open with an unhandled exception
        # instead of a typed denial (review finding D1).
        if not 0 <= value <= MAX_PAYLOAD_INT:
            return "count is out of the bounded range"
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else "float must be finite"
    if isinstance(value, str):
        if len(value) > MAX_PAYLOAD_STRING_CHARS:
            return "string exceeds the bounded length"
        if any(character in value for character in ("\n", "\r", "\x00")):
            return "string contains control characters"
        return None
    if isinstance(value, Mapping):
        if len(value) > MAX_PAYLOAD_KEYS:
            return "object has too many keys"
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 64:
                return "object key is oversized"
            if _is_private_key(key):
                return "private field is not releasable at any depth: " + key
            error = _payload_error(item, depth + 1)
            if error:
                return error
        return None
    return "unsupported payload type"


def _string_tuple_errors(value: Any, label: str) -> list:
    """Validate a tuple of bounded, non-empty strings."""
    if not isinstance(value, tuple):
        return [label + " must be a tuple of strings"]
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 64:
            return [label + " entries must be bounded non-empty strings"]
    return []


def _deadline_errors(value: Any) -> list:
    """Validate an ISO-8601 UTC deadline without guessing its meaning."""
    errors: list = []
    if not isinstance(value, str):
        return ["deadline must be a string"]
    if len(value) > 40:
        errors.append("deadline exceeds the bounded length")
        return errors
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ["deadline must be an ISO-8601 UTC timestamp"]
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        errors.append("deadline must carry an explicit UTC offset")
    return errors


def _reject_unknown(obj: Mapping[str, Any], allowed: Sequence[str], where: str) -> None:
    unknown = sorted(set(obj) - set(allowed))
    if unknown:
        raise ContractError(where + ": unknown field(s) " + ", ".join(unknown))


def _check_str(value: Any, label: str, *, allow_empty: bool = False, limit: Optional[int] = None) -> str:
    if not isinstance(value, str):
        raise ContractError(label + " must be a string")
    if not allow_empty and not value.strip():
        raise ContractError(label + " must not be empty")
    if limit is not None and len(value) > limit:
        raise ContractError(label + " exceeds the bounded limit of " + str(limit) + " characters")
    return value


def _check_bounded_int(value: Any, label: str, low: int, high: int) -> int:
    """Type- and range-check an integer, including bool and non-finite inputs."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(label + " must be an integer")
    if not low <= value <= high:
        raise ContractError(label + " must be in {}..{}".format(low, high))
    return value


def _mapping(value: Any, label: str) -> dict:
    """Accept only a real mapping; never coerce a pair-list into a dict."""
    if not isinstance(value, Mapping):
        raise ContractError(label + " must be a mapping")
    for key in value:
        if not isinstance(key, str) or not key.strip():
            raise ContractError(label + " keys must be bounded non-empty strings")
    return dict(value)


def _str_tuple(value: Any, label: str) -> Tuple[str, ...]:
    """Accept a sequence of bounded strings; refuse a bare string or a scalar."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ContractError(label + " must be a sequence of strings")
    return tuple(
        _check_str(item, label + " entries", limit=MAX_ENVELOPE_ID_CHARS)
        for item in value
    )


def _check_optional_id(value: Any, label: str) -> Optional[str]:
    """An optional identifier field: either absent or a bounded string."""
    if value is None:
        return None
    return _check_str(value, label, limit=MAX_ENVELOPE_ID_CHARS)


def _check_optional_positive(value: Any, label: str,
                              low: float = 1.0, high: float = 10 ** 12) -> Optional[float]:
    if value is None:
        return None
    try:
        # Bounded before any conversion: a budget of 10**400 raised a bare
        # OverflowError out of math.isfinite (audit round 8).
        return float(bounded_number(value, label, low, high))
    except ContractError:
        raise ContractError(label + " must be a positive number in range") from None


@dataclass(frozen=True)
class TaskEnvelope:
    """A unit of work handed to Boru Core."""

    task_id: str
    goal: str
    complexity: str = "simple"
    capability_tags: Tuple[str, ...] = ()
    priority: int = 0
    parent_task_id: Optional[str] = None
    workflow_revision: int = SCHEMA_VERSION
    routing_mode: str = "AUTO"
    inference_scope: str = "LOCAL_ONLY"
    execution_profile: str = "LOCAL_ISOLATED"
    disclosure_policy: str = "MINIMUM_NECESSARY"
    allowed_agent_ids: Tuple[str, ...] = ()
    max_parallel: int = 1
    token_budget: Optional[int] = None
    cost_budget_usd: Optional[float] = None
    max_attempts: int = 1
    idempotency_key: Optional[str] = None
    requester_identity: str = "owner"
    consent_reference: Optional[str] = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    # Optional owner-side scheduling hints (never a permission grant).
    deadline: Optional[str] = None
    selected_provider: Optional[str] = None
    selected_model: Optional[str] = None
    schema_version: int = SCHEMA_VERSION

    def validate(self) -> list:
        """Return a list of contract violations; empty means well formed."""
        errors: list = []
        for name, value, limit in (
            ("task_id", self.task_id, MAX_ENVELOPE_ID_CHARS),
            ("goal", self.goal, MAX_ENVELOPE_GOAL_CHARS),
            ("requester_identity", self.requester_identity, MAX_ENVELOPE_ID_CHARS),
        ):
            try:
                _check_str(value, name, limit=limit)
            except ContractError as exc:
                errors.append(str(exc))
        for name, value in (("idempotency_key", self.idempotency_key),
                            ("parent_task_id", self.parent_task_id),
                            ("consent_reference", self.consent_reference)):
            if value is not None:
                try:
                    _check_optional_id(value, name)
                except ContractError as exc:
                    errors.append(str(exc))
        if self.complexity not in COMPLEXITY_LEVELS:
            errors.append("unknown complexity")
        if self.routing_mode not in OPTIMIZATION_MODES:
            errors.append("unknown routing_mode")
        if self.inference_scope not in INFERENCE_SCOPES:
            errors.append("unknown inference_scope")
        if self.execution_profile not in EXECUTION_PROFILES:
            errors.append("unknown execution_profile")
        if self.disclosure_policy not in DISCLOSURE_POLICIES:
            errors.append("unknown disclosure_policy")
        # Defence in depth, mirroring ``Policy.validate``: a cloud Shell profile
        # is unconstructible without remote inference, and a task that claims
        # one of them while refusing remote inference is refused here rather
        # than being handed on as "well formed" (finding D5).  The full
        # precondition set (sandbox, independent live consent) lives on the
        # policy, which owns those switches; the envelope can only report the
        # part of the combination it itself declares.
        if self.execution_profile in CLOUD_SHELL_PROFILES and self.inference_scope != "CLOUD_ALLOWED":
            errors.append("cloud Shell profile requires CLOUD_ALLOWED inference_scope")
        if self.execution_profile in CLOUD_SHELL_PROFILES and self.disclosure_policy != "SCOPED_APPROVED":
            errors.append("cloud Shell profile requires SCOPED_APPROVED disclosure_policy")
        if self.disclosure_policy == "SCOPED_APPROVED" and not (
                self.inference_scope == "CLOUD_ALLOWED"
                and self.execution_profile in CLOUD_SHELL_PROFILES):
            errors.append("SCOPED_APPROVED disclosure requires a cloud Shell profile")
        # A remote provider cannot be selected by a task that refuses remote
        # inference.  ``LOCAL_PROVIDERS`` is the authoritative local set, so the
        # answer is decidable from the envelope alone (finding D5).
        if self.inference_scope != "CLOUD_ALLOWED" and self.selected_provider is not None \
                and self.selected_provider not in LOCAL_PROVIDERS:
            errors.append(self.selected_provider + " is not a local provider under "
                          + self.inference_scope)
        for label, value, high in (
            ("max_parallel", self.max_parallel, MAX_ENVELOPE_PARALLEL),
            ("max_attempts", self.max_attempts, MAX_ENVELOPE_ATTEMPTS),
            ("workflow_revision", self.workflow_revision, MAX_ENVELOPE_REVISION),
            ("priority", self.priority, MAX_ENVELOPE_PRIORITY),
        ):
            low = 0 if label == "priority" else 1
            try:
                _check_bounded_int(value, label, low, high)
            except ContractError as exc:
                errors.append(str(exc))
        errors.extend(_string_tuple_errors(self.capability_tags, "capability_tags"))
        errors.extend(_string_tuple_errors(self.allowed_agent_ids, "allowed_agent_ids"))
        try:
            _check_optional_positive(self.token_budget, "token_budget",
                                      1.0, MAX_TOKEN_BUDGET)
            _check_optional_positive(self.cost_budget_usd, "cost_budget_usd",
                                      MIN_COST_BUDGET_USD, MAX_COST_BUDGET_USD)
            if self.token_budget is not None and self.token_budget > MAX_TOKEN_BUDGET:
                errors.append("token_budget exceeds the bounded limit of " + str(MAX_TOKEN_BUDGET))
            if self.cost_budget_usd is not None and self.cost_budget_usd > MAX_COST_BUDGET_USD:
                errors.append("cost_budget_usd exceeds the bounded limit of " + str(MAX_COST_BUDGET_USD))
        except ContractError as exc:
            errors.append(str(exc))
        if self.deadline is not None:
            errors.extend(_deadline_errors(self.deadline))
        if (self.selected_provider is None) != (self.selected_model is None):
            errors.append("selected_provider and selected_model must be provided together")
        for name, value in (("selected_provider", self.selected_provider), ("selected_model", self.selected_model)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128):
                errors.append(name + " must be a bounded non-empty string")
        leak = sorted(set(self.payload) & FORBIDDEN_RESULT_KEYS)
        if leak:
            errors.append("payload may not carry private fields: " + ", ".join(leak))
        payload_error = _envelope_payload_error(self.payload)
        if payload_error:
            errors.append("payload rejected: " + payload_error)
        if self.schema_version != SCHEMA_VERSION:
            errors.append("unsupported schema_version")
        return errors

    def assert_valid(self) -> None:
        errors = self.validate()
        if errors:
            raise ContractError("; ".join(errors))

    def to_dict(self) -> dict:
        data = {}
        for name in _names(TaskEnvelope):
            data[name] = getattr(self, name)
        data["capability_tags"] = list(self.capability_tags)
        data["allowed_agent_ids"] = list(self.allowed_agent_ids)
        data["payload"] = dict(self.payload)
        return data

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> "TaskEnvelope":
        if not isinstance(obj, Mapping):
            raise ContractError("task envelope must be a mapping")
        _reject_unknown(obj, _names(cls), "TaskEnvelope")
        _required = ("task_id", "goal")
        for name in _required:
            if name not in obj:
                raise ContractError("TaskEnvelope: missing " + name)
        kwargs = dict(obj)
        # Never coerce: ``tuple("text")`` yields ('t','e','x','t') and
        # ``dict("ab")`` raises an untyped ValueError, both on the documented
        # untrusted-JSON entry point (finding D4).
        kwargs["capability_tags"] = _str_tuple(obj.get("capability_tags", ()), "capability_tags")
        kwargs["allowed_agent_ids"] = _str_tuple(obj.get("allowed_agent_ids", ()), "allowed_agent_ids")
        kwargs["payload"] = _mapping(obj.get("payload", {}), "payload")
        envelope = cls(**kwargs)  # type: ignore[arg-type]
        envelope.assert_valid()
        return envelope

    #: Axes a child task may never override: permission is inherited, never widened.
    _PROTECTED_AXES = frozenset(
        {"routing_mode", "inference_scope", "execution_profile", "disclosure_policy"}
    )
    #: Lineage and accountability fields: a child inherits them from its parent
    #: and can never rewrite them, or a derived task could claim another
    #: requester, another consent reference or another parentage.
    _PROTECTED_LINEAGE = frozenset(
        {"parent_task_id", "requester_identity", "consent_reference"}
    )

    def child(self, task_id: str, goal: str, **overrides: Any) -> "TaskEnvelope":
        """Derive a child task that inherits this task's policy axes.

        Attempting to override any protected axis raises ``ContractError``: a
        parent cannot grant a child more inference, execution or disclosure
        rights than it holds.
        """
        widened = sorted(self._PROTECTED_AXES & set(overrides))
        if widened:
            raise ContractError("child task may not override policy axes: " + ", ".join(widened))
        forged = sorted(self._PROTECTED_LINEAGE & set(overrides))
        if forged:
            raise ContractError("child task may not override lineage fields: " + ", ".join(forged))
        unknown = sorted(set(overrides) - set(_names(TaskEnvelope)))
        if unknown:
            # A bare keyword would otherwise surface as an untyped TypeError.
            raise ContractError("unknown child override(s): " + ", ".join(unknown))
        for name in ("token_budget", "cost_budget_usd", "max_parallel", "max_attempts"):
            if name in overrides and overrides[name] is not None:
                current = getattr(self, name)
                if current is not None and overrides[name] > current:
                    raise ContractError(name + " cannot exceed the parent limit")
        base = dict(
            parent_task_id=self.task_id,
            complexity=self.complexity,
            capability_tags=self.capability_tags,
            routing_mode=self.routing_mode,
            inference_scope=self.inference_scope,
            execution_profile=self.execution_profile,
            disclosure_policy=self.disclosure_policy,
            token_budget=self.token_budget,
            cost_budget_usd=self.cost_budget_usd,
            requester_identity=self.requester_identity,
            consent_reference=self.consent_reference,
            allowed_agent_ids=self.allowed_agent_ids,
        )
        base.update(overrides)
        child = TaskEnvelope(task_id=task_id, goal=goal, **base)
        # The returned child is itself a valid envelope: a malformed override
        # raises here instead of producing a task the queue would have to
        # reject later (finding D6).
        child.assert_valid()
        return child


@dataclass(frozen=True)
class AgentResult:
    """Verified outcome of one task attempt."""

    task_id: str
    attempt_id: str
    status: str
    model_provider: str = ""
    model_id: str = ""
    evidence_class: str = "unknown"
    typed_result: Mapping[str, Any] = field(default_factory=dict)
    child_session_ref: Optional[str] = None
    evidence_refs: Tuple[str, ...] = ()
    duration_ms: Optional[int] = None
    usage_if_observed: Mapping[str, Any] = field(default_factory=dict)
    redaction_policy_revision: int = SCHEMA_VERSION
    authorization_receipt_id: Optional[str] = None
    disclosure_level: str = "L0"
    error_kind: Optional[str] = None
    error_message: Optional[str] = None
    schema_version: int = SCHEMA_VERSION

    def validate(self, max_result_fields: int = DEFAULT_MAX_RESULT_FIELDS) -> list:
        errors: list = []
        for name, value in (("task_id", self.task_id), ("attempt_id", self.attempt_id)):
            try:
                _check_str(value, name)
            except ContractError as exc:
                errors.append(str(exc))
        if self.status not in RESULT_STATUSES:
            errors.append("unknown result status")
        if self.evidence_class not in EVIDENCE_CLASSES:
            errors.append("unknown evidence class")
        if self.disclosure_level not in DISCLOSURE_LEVELS:
            errors.append("unknown disclosure level")
        if self.status == "completed":
            if not self.model_provider.strip() or not self.model_id.strip():
                errors.append("completed result must name provider and model")
        leak = sorted(set(self.typed_result) & FORBIDDEN_RESULT_KEYS)
        if leak:
            errors.append("typed_result may not carry private fields: " + ", ".join(leak))
        payload_error = _payload_error(dict(self.typed_result))
        if payload_error:
            errors.append("typed_result rejected: " + payload_error)
        usage_error = _payload_error(dict(self.usage_if_observed))
        if usage_error:
            errors.append("usage_if_observed rejected: " + usage_error)
        if len(self.typed_result) > max_result_fields:
            errors.append("typed_result exceeds max_result_fields")
        for index, ref in enumerate(self.evidence_refs):
            try:
                _check_str(ref, "evidence_refs[{}]".format(index), limit=MAX_ENVELOPE_ID_CHARS)
            except ContractError as exc:
                errors.append(str(exc))
        if self.duration_ms is not None:
            try:
                _check_bounded_int(self.duration_ms, "duration_ms", 0, MAX_DURATION_MS)
            except ContractError as exc:
                errors.append(str(exc))
        for name, value in (("child_session_ref", self.child_session_ref),
                            ("authorization_receipt_id", self.authorization_receipt_id)):
            if value is not None:
                try:
                    _check_optional_id(value, name)
                except ContractError as exc:
                    errors.append(str(exc))
        if self.schema_version != SCHEMA_VERSION:
            errors.append("unsupported schema_version")
        if self.redaction_policy_revision != SCHEMA_VERSION:
            errors.append("unsupported redaction_policy_revision")
        return errors

    def assert_valid(self, max_result_fields: int = DEFAULT_MAX_RESULT_FIELDS) -> None:
        errors = self.validate(max_result_fields)
        if errors:
            raise ContractError("; ".join(errors))

    def to_dict(self) -> dict:
        data = {}
        for name in _names(AgentResult):
            data[name] = getattr(self, name)
        data["evidence_refs"] = list(self.evidence_refs)
        data["typed_result"] = dict(self.typed_result)
        data["usage_if_observed"] = dict(self.usage_if_observed)
        return data

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> "AgentResult":
        if not isinstance(obj, Mapping):
            raise ContractError("agent result must be a mapping")
        _reject_unknown(obj, _names(cls), "AgentResult")
        missing = [n for n in ("task_id", "attempt_id", "status") if n not in obj]
        if missing:
            raise ContractError("AgentResult: missing field(s) " + ", ".join(missing))
        kwargs = dict(obj)
        # The inbound direction is validated exactly like the outbound one: a
        # pair-list smuggled in as ``typed_result`` would otherwise be coerced
        # by ``dict(...)`` and a forbidden key would ride straight past the
        # privacy gate (finding D3).  ``TaskEnvelope.from_dict`` already does
        # this; the result contract is now symmetric with it.
        kwargs["evidence_refs"] = _str_tuple(obj.get("evidence_refs", ()), "evidence_refs")
        kwargs["typed_result"] = _mapping(obj.get("typed_result", {}), "typed_result")
        kwargs["usage_if_observed"] = _mapping(obj.get("usage_if_observed", {}), "usage_if_observed")
        result = cls(**kwargs)  # type: ignore[arg-type]
        result.assert_valid()
        return result
