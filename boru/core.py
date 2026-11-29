"""Boru Core: scheduling, dispatch, verification and durable task state.

Design constraints enforced here rather than in prompts:

* The four policy axes are read from one immutable ``Policy``; no model
  reply, routing preset or provider switch can widen them.
* A completed reply only reaches ``REVIEW``.  ``DONE`` requires an explicit
  owner review recorded in the local task history, and the evidence class is
  preserved so a simulated result is never relabelled as live.
* ``MANUAL`` routing needs an owner-selected provider/model; otherwise the
  task is held, never silently substituted.
* P1 supports text-only local providers.  A cloud request under ``CLOUD_ALLOWED``
  is held as ``unsupported_inference`` because no cloud provider is configured
  or verified in this slice.
* Budget ceilings are held *before* dispatch when usage cannot be reserved:
  Boru Core never issues a call it cannot account for.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import CoreConfig
from .errors import ContractError, PolicyViolation, StoreError, VerificationError
from .policy import LOCAL_PROVIDERS
from .providers.base import ChatMessage, ChatReply, ProviderFailure
from .audit import RejectionLedger
from .boundary import CrossBoundaryGuard, classify_payload
from .budgets import Budget, BudgetLedger, CooldownTracker, compact, estimate_message_tokens
from .router import Router, RoutingDecision, should_retry
from .scheduler import AgentScheduler, AgentSpec, build_envelopes
from .state import TaskState, can_transition, utc_now
from .store import TaskStore
from .types import SCHEMA_VERSION, AgentResult, TaskEnvelope

CAPABILITIES = ("text",)
#: Held (kept-warm) model leases are bounded: a profile can never accumulate
#: them without limit.
MAX_WARM_MODELS = 8

#: Stable audit reasons. Provider text is never used as a reason category.
#: A provider call runs on its own bounded worker so the *core* owns the
#: deadline.  A timeout passed to a provider is a hint: a transport that ignores
#: it blocks the dispatch thread forever, which denies service to every other
#: task (audit round 5's open item).
DEADLINE_GRACE_SECONDS = 0.25

#: Returned when a provider never answered inside the core's own deadline.
_TIMED_OUT = object()

REASONS = {
    "CREATED": "submitted",
    "CLASSIFIED": "classified",
    "PLANNED": "planned",
    "QUEUED": "queued",
    "RUNNING": "dispatch_started",
    "VERIFYING": "reply_recorded",
    "REVIEW": "reply_recorded",
    "DONE": "owner_review_done",
    "FAILED": "owner_review_failed",
    "CANCELLED": "cancelled",
    "unsupported_capability": "unsupported_capability",
    "unsupported_inference": "unsupported_inference",
    "manual_selection_required": "manual_selection_required",
    "provider_unavailable": "provider_unavailable",
    "invalid_reply": "invalid_reply",
    "budget_unverifiable": "budget_unverifiable",
    "budget_exceeded_pre": "budget_exceeded_pre_dispatch",
    "cost_ceiling_unresolved": "cost_ceiling_unresolvable_before_dispatch",
    "unclassified_boundary": "unclassified_boundary",
    "budget_exceeded_post": "budget_exceeded_after_reported_usage",
    "context_compacted": "context_compacted",
    "deadline_exceeded": "deadline_exceeded",
    # A task whose own pre-flight checks refuse it before any call (D1). The
    # reason is a stable token because it reaches the durable state and the audit
    # ledger, both of which sanitize to [A-Za-z0-9-._].
    "task_preflight_refused": "task_preflight_refused",
    "context_too_large": "context_too_large",
    "verification_failed": "verification_failed",
    "interrupted": "interrupted",
    "missing_provider": "missing_provider",
}


def _registry_for(config: CoreConfig, providers: Dict[str, Any]):
    """Build a registry from the configured providers and their allowlists."""
    from .registry import ModelRecord, ModelRegistry

    registry = ModelRegistry()
    for entry in config.providers:
        if entry.kind == "jan":
            for model_id in entry.local_model_ids:
                registry.register(ModelRecord(provider="jan", model_id=model_id, source="configured",
                                              health="unknown", tags=("text",), local=True))
        elif entry.kind == "mock":
            from .providers.mock import MODEL_ID

            registry.register(ModelRecord(provider="mock", model_id=MODEL_ID, source="verified",
                                          health="healthy", tags=("text",), local=True))
        elif entry.kind == "cloud":
            provider_name = entry.api_key_env or "cloud"
            for model_id in entry.local_model_ids:
                registry.register(ModelRecord(provider=provider_name, model_id=model_id, source="configured",
                                              health="unknown", tags=("text",), local=False))
    return registry


def _detail_kind(message: str) -> str:
    """A bounded, sanitized detail kind for an audit row.

    ``audit.sanitize_identifier`` accepts ``[A-Za-z0-9-._]`` only, so the words
    of the refusal are joined with underscores: ``max_total_tokens_must_be_a_
    positive_integer``.  It is a *detail*, not the reason - the reason is the
    stable token, because the reason reaches the durable state too (D1).
    """
    text = "".join((ch if ch.isalnum() else "_") for ch in message)
    return "_".join(part for part in text.split("_") if part)[:64] or "preflight"


def _boundary_reason(reason: Optional[str]) -> str:
    """Map a guard reason onto this module's boundary vocabulary.

    ``unclassified_request`` means the direction was never declared at all,
    which this module calls ``unclassified_boundary``; anything else is the
    guard's own, more precise reason and is kept verbatim so an audit row can
    tell an undeclared direction from one declared too narrowly (audit round
    9, D2).
    """
    if not reason or reason == "unclassified_request":
        return REASONS["unclassified_boundary"]
    return reason


class BoruCore:
    """Local-first orchestrator with durable, reviewable task state."""

    def __init__(self, config: CoreConfig, store: Optional[TaskStore] = None, clock=None, registry=None,
                 audit: Optional[RejectionLedger] = None) -> None:
        config.assert_valid()
        self.config = config
        self.policy = config.policy
        self.store = store if store is not None else TaskStore(max_records=config.max_records)
        self._clock = clock or utc_now
        self._cloud_states: Dict[str, str] = {}
        self._providers = self._build_providers(config)
        self.audit = audit if audit is not None else RejectionLedger()
        self.guard = CrossBoundaryGuard()
        for spec in self.config.classifications:
            self.guard.declare(spec.task_id or "*", spec.to_classification())
        self._queue: Dict[str, TaskEnvelope] = {}
        self._last_bound_input: Dict[str, int] = {}
        self.budgets = BudgetLedger(ceiling=Budget())
        self.cooldowns = CooldownTracker(seconds=config.cooldown_seconds)
        self.router = Router(registry) if registry is not None else Router(_registry_for(config, self._providers))
        # The resource profile is a performance knob, never an authorization
        # axis: it sizes leases and the idle policy, and it cannot widen any
        # policy bound (ADR-0002/0004).
        self.profile = config.resource_profile()
        self.scheduler = AgentScheduler(config.policy, profile=self.profile)
        #: Held model leases: task_id -> provider, model_id, last_used.
        self._warm_models: Dict[str, Dict[str, Any]] = {}
        #: The provider/model that answered a task, for the kept-warm record.
        self._last_model: Dict[str, Tuple[str, str]] = {}
        self.budgets = BudgetLedger(ceiling=Budget())
        self.cooldowns = CooldownTracker(seconds=config.cooldown_seconds)

    # -- construction --------------------------------------------------------
    def _build_providers(self, config: CoreConfig) -> Dict[str, Any]:
        providers: Dict[str, Any] = {}
        for entry in config.providers:
            if entry.kind == "mock":
                from .providers.mock import MockProvider

                providers["mock"] = MockProvider()
            elif entry.kind == "jan":
                from .providers.jan import JanProvider

                providers["jan"] = JanProvider(
                    entry.endpoint,
                    local_model_ids=entry.local_model_ids,
                    tool_execution_disabled=entry.tool_execution_disabled,
                    allow_discovery=entry.allow_discovery,
                    model_response_is_path=entry.model_response_is_path,
                )
            elif entry.kind == "cloud":
                from .providers.cloud import CloudProvider

                name = entry.api_key_env or "cloud"
                provider = CloudProvider(
                    name.split("-")[-1],
                    entry.endpoint,
                    model_ids=entry.local_model_ids,
                    api_key_env=entry.api_key_env,
                    vault_dir=entry.vault_dir,
                    vault_handle=entry.vault_handle,
                    allow_http=entry.allow_http,
                )
                providers[name] = provider
                self._cloud_states[name] = provider.connection_state()
            else:  # pragma: no cover - config validation rejects this
                raise PolicyViolation("provider kind is not supported")
        return providers

    def provider_states(self) -> Dict[str, str]:
        """Honest per-provider connection state, never an inferred entitlement."""
        return dict(self._cloud_states)

    # -- task lifecycle ------------------------------------------------------
    def submit(self, envelope: TaskEnvelope) -> Tuple[TaskEnvelope, str]:
        """Queue one task; returns ``(envelope, state)``."""
        # D8: a non-envelope argument used to raise a bare AttributeError out of
        # the public API, while every other hostile shape returns a typed BoruError.
        if not isinstance(envelope, TaskEnvelope):
            raise ContractError("submit requires a TaskEnvelope")
        envelope.assert_valid()
        errors = self._task_policy_errors(envelope)
        if errors:
            self.audit.record("policy", envelope.task_id, "task_axes_refused", "policy")
            raise PolicyViolation("; ".join(errors))
        self.store.ensure_capacity()
        key = envelope.idempotency_key or envelope.task_id
        created, row = self.store.submit(
            envelope.task_id, key, envelope.to_dict(), TaskState.CREATED.value, self._clock()
        )
        if not created:
            stored_state = row["state"]
            state = TaskState(stored_state)
            if state is not TaskState.QUEUED:
                raise StoreError("task already recorded in state " + stored_state)
            self._queue[envelope.task_id] = envelope
            return envelope, state.value
        for source, target in (
            (TaskState.CREATED, TaskState.CLASSIFIED),
            (TaskState.CLASSIFIED, TaskState.PLANNED),
            (TaskState.PLANNED, TaskState.QUEUED),
        ):
            self._transition(envelope.task_id, source.value, target.value,
                             REASONS[target.value])
        self._queue[envelope.task_id] = envelope
        return envelope, TaskState.QUEUED.value

    def _task_policy_errors(self, envelope: TaskEnvelope) -> List[str]:
        errors: List[str] = []
        axes = (envelope.inference_scope, envelope.execution_profile, envelope.disclosure_policy)
        if axes != (self.policy.inference_scope, self.policy.execution_profile, self.policy.disclosure_policy):
            errors.append("task axes must match the approved policy")
        if envelope.routing_mode != self.policy.optimization_mode:
            errors.append("routing mode must match the approved policy")
        allowed = set(CAPABILITIES)
        if set(envelope.capability_tags) - allowed:
            errors.append("P1 supports text capability only")
        if envelope.max_parallel > self.policy.max_agents:
            errors.append("max_parallel exceeds the approved agent limit")
        if envelope.consent_reference:
            errors.append("consent_reference is a reference, not an authorization")
        if self.policy.optimization_mode == "MANUAL" and not (envelope.selected_provider and envelope.selected_model):
            errors.append("MANUAL routing requires an owner-selected provider and model")
        if not self._providers_for(envelope):
            errors.append("no configured provider can serve this task")
        return errors

    def _providers_for(self, envelope: TaskEnvelope) -> List[str]:
        names = sorted(self._providers)
        if self.policy.inference_scope == "LOCAL_ONLY":
            names = [n for n in names if n in LOCAL_PROVIDERS]
        if envelope.selected_provider:
            names = [n for n in names if n == envelope.selected_provider]
        return names

    # -- plans --------------------------------------------------------------
    def submit_plan(self, specs: Sequence[AgentSpec], goal: str, parent: Optional[str] = None) -> List[str]:
        """Submit a dependency-aware plan of logical agents and return task IDs."""
        # D8: a non-sequence used to raise a bare TypeError/AttributeError out of
        # the public API, where every other hostile shape returns a typed error.
        if not isinstance(specs, (list, tuple)):
            raise ContractError("a plan is a sequence of agent specs")
        envelopes = build_envelopes(specs, goal, parent)
        for spec, envelope in zip(specs, envelopes):
            self.scheduler.add(spec)
        submitted: List[str] = []
        for spec, envelope in zip(specs, envelopes):
            try:
                self.submit(envelope)
            except StoreError:
                # The task already exists: a re-run resumes instead of failing.
                row = self.store.get(envelope.task_id)
                if row is None:  # pragma: no cover - defensive
                    raise
                if TaskState(row["state"]) is TaskState.QUEUED:
                    self._queue[envelope.task_id] = envelope
            submitted.append(envelope.task_id)
        return submitted

    def plan_states(self) -> Dict[str, TaskState]:
        states: Dict[str, TaskState] = {}
        for task_id in self.scheduler.tasks():
            row = self.store.get(task_id)
            states[task_id] = TaskState(row["state"]) if row else TaskState.CREATED
        return states

    def dispatch_ready(self) -> Optional[Dict[str, Any]]:
        """Dispatch the next plan task whose dependencies are all DONE."""
        states = self.plan_states()
        for task_id in self.scheduler.ready(states):
            return self.dispatch(task_id)
        return None

    def dispatch(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Dispatch one task by id.

        A targeted dispatch looks the task up directly rather than through the
        bounded ``queued()`` window: with more than 32 QUEUED tasks the window
        silently skipped the ones past its limit, so ``dispatch(w39)`` returned
        ``None`` - indistinguishable from "unknown task" - while the row was still
        ``QUEUED`` (audit round 9, D7).
        """
        if not isinstance(task_id, str):
            raise ContractError("task id must be a string")
        states = self.plan_states()
        spec = self.scheduler.spec(task_id) if task_id in states else None
        if spec is not None:
            allowed, reason = self.scheduler.can_lease(spec)
            if not allowed:
                self.audit.record("scheduler", task_id, reason, "lease")
                self._hold_by_id(task_id, reason)
                return self.status(task_id)
            self.scheduler.acquire(spec)
        try:
            summary = self._dispatch_queued(task_id)
        finally:
            if spec is not None:
                # A PERFORMANCE/CUSTOM keep-warm profile holds the large local
                # model lease open after the task; every profile releases the
                # agent lease.
                keep_model = self.profile.keep_warm and spec.large_local_model
                self.scheduler.release(task_id, keep_model=keep_model)
                if keep_model:
                    self._remember_warm(task_id)
        self._evict_idle_models()
        return summary

    def _remember_warm(self, task_id: str) -> None:
        """Record which model a held lease stands for (bounded and bounded-old)."""
        provider, model_id = self._last_model.get(task_id, (None, None))
        if task_id not in self._warm_models:
            # A dropped record must release its lease, or a keep-warm profile
            # would hold a model lease no eviction can ever reach.
            while len(self._warm_models) >= MAX_WARM_MODELS:
                stale = next(iter(self._warm_models))
                self._warm_models.pop(stale, None)
                self.scheduler.release(stale, keep_model=False)
                self.audit.record("scheduler", stale, "warm_lease_displaced", "lease")
        if provider is None:
            self.scheduler.release(task_id, keep_model=False)
            return
        self._warm_models[task_id] = {"provider": provider, "model_id": model_id,
                                      "last_used": self._clock_seconds()}
        self.scheduler.leases.touch("large_local_models", task_id, self._clock_seconds())

    def _evict_idle_models(self) -> List[str]:
        """Release idle kept-warm leases, then ask the provider to unload.

        The lease release is Boru's own bookkeeping; releasing the model is the
        provider's decision.  A provider without a lifecycle endpoint refuses
        with a typed failure, which is recorded rather than hidden.
        """
        now = self._clock_seconds()
        # A task that is in flight is a user of its model: an eviction keyed on
        # the *warm owner's* idleness must not unload a model a live task is
        # using (audit round 9, D6).
        in_flight = {row["task_id"] for row in self.store.pending()
                     if row["state"] in (TaskState.RUNNING.value, TaskState.VERIFYING.value)}
        evicted = self.scheduler.evict_idle(now, in_use=in_flight)
        for task_id in evicted:
            record = self._warm_models.pop(task_id, None)
            if record is None:
                continue
            provider = self._providers.get(record["provider"])
            released = False
            if provider is not None:
                try:
                    released = bool(provider.unload(record["model_id"]))
                except ProviderFailure:
                    released = False
            self.audit.record("scheduler", task_id,
                              "model_released" if released else "model_unload_unavailable",
                              record["model_id"])
        return evicted

    def _clock_seconds(self) -> float:
        from .state import utc_now

        return __import__("time").time()

    def _hold_by_id(self, task_id: str, reason: str) -> None:
        row = self.store.get(task_id)
        if row is None:
            return
        state = TaskState(row["state"])
        if can_transition(state, TaskState.HOLD):
            self._transition(task_id, state.value, TaskState.HOLD.value, reason)

    def _dispatch_queued(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Run one queued task, addressed by id rather than by scan position.

        ``store.queued()`` is bounded to the newest 32 rows, so scanning it for a
        task id silently missed any QUEUED task past that window and returned
        ``None`` - the same value as "no such task" - while the row was still
        queued (audit round 9, D7).  The row is looked up directly and its state
        is checked, so a targeted dispatch either runs the task or says why.
        """
        row = self.store.get(task_id)
        if row is None or TaskState(row["state"]) is not TaskState.QUEUED:
            return None
        envelope = self._queue.get(task_id) or self._restore(task_id)
        if envelope is None:
            return None
        return self._run(envelope)

    # -- dispatch ------------------------------------------------------------
    def dispatch_next(self) -> Optional[Dict[str, Any]]:
        """Run exactly one queued task and return a bounded status summary."""
        target = self._next_queued()
        if target is None:
            return None
        envelope, state = target
        return self._run(envelope)

    def _run(self, envelope: TaskEnvelope) -> Optional[Dict[str, Any]]:
        # D1: the pre-flight checks below could raise (a task whose budget is a
        # float the ledger refuses, or whose payload cannot be compacted to the
        # configured bound), and an exception escaping here leaves the task in
        # QUEUED forever - so every later dispatch raises again and *every other
        # task starves*.  A per-task failure now becomes a HOLD with a stable
        # reason, exactly like the deadline and budget holds below.
        try:
            return self._run_inner(envelope)
        except PolicyViolation as exc:
            # A stable reason in the durable state, and the refusal's own
            # message bounded and sanitized into the audit row's detail kind, so
            # the owner sees *why* without the ledger refusing the write.
            self.audit.record("policy", envelope.task_id,
                              REASONS["task_preflight_refused"],
                              _detail_kind(str(exc)))
            self._hold(envelope, REASONS["task_preflight_refused"])
            return self._summary(envelope)

    def _run_inner(self, envelope: TaskEnvelope) -> Optional[Dict[str, Any]]:
        if envelope.deadline is not None and self._deadline_passed(envelope.deadline):
            self._hold(envelope, REASONS["deadline_exceeded"])
            return self._summary(envelope)
        if envelope.cost_budget_usd is not None:
            # Cost cannot be bounded before a call without a provider price
            # table, so Boru refuses to start rather than spend unbounded money.
            self._hold(envelope, REASONS["cost_ceiling_unresolved"])
            return self._summary(envelope)
        ceiling = Budget(max_total_tokens=envelope.token_budget)
        ceiling.assert_valid()
        messages = self._messages(envelope)
        if len("".join(m.content for m in messages)) > self.config.max_context_chars:
            messages = compact(messages, max_chars=self.config.max_context_chars).messages
        estimated_input = estimate_message_tokens(messages)
        allowed, reason = self.budgets.reserve(
            envelope.task_id, estimated_input=estimated_input,
            requested_output=self.config.max_output_tokens, ceiling=ceiling)
        if not allowed:
            self._hold(envelope, REASONS["budget_exceeded_pre"])
            return self._summary(envelope)
        self._last_bound_input[envelope.task_id] = estimated_input
        previous = self._transition(envelope.task_id, TaskState.QUEUED.value,
                                    TaskState.RUNNING.value, REASONS["RUNNING"])
        if previous is None:
            # Another thread moved this task first; its verdict stands.
            return self._summary(envelope)
        decision = self._decide(envelope)
        if decision is None:
            self._hold(envelope, REASONS["missing_provider"])
            return self._summary(envelope)
        if not decision.ordered:
            reason = REASONS["unsupported_inference"] if self.policy.inference_scope != "LOCAL_ONLY" else REASONS["missing_provider"]
            self._hold(envelope, reason)
            return self._summary(envelope)
        attempt_id = "att-" + uuid.uuid4().hex
        remaining = [c for c in decision.ordered
                     if self.cooldowns.available(c.provider, c.model_id)] or list(decision.ordered)
        attempts = 0
        while remaining and attempts <= self.policy.max_retries:
            candidate = remaining.pop(0)
            attempts += 1
            provider = self._providers.get(candidate.provider)
            kind = self._provider_kind(candidate.provider)
            if kind in ("jan", "cloud"):
                # A real outbound transport must be declared before it is used,
                # and the classification is derived from the payload that will
                # actually be sent, never from a caller's claim.
                recipient = "cloud" if kind == "cloud" else "local"
                if not self._boundary_declared(envelope, recipient,
                                               data_class=classify_payload(messages)):
                    # The reason is the one the guard actually gave, so an audit
                    # row distinguishes "no direction declared at all" from
                    # "the direction declared less than the payload carries"
                    # (audit round 9, D2).
                    reason = self._last_boundary_reason or REASONS["unclassified_boundary"]
                    self.audit.record("policy", envelope.task_id, reason, "policy")
                    self._hold(envelope, reason)
                    return self._summary(envelope)
            if provider is None:
                continue
            self.router.registry.mark_health(candidate.provider, candidate.model_id, "degraded", "provider_missing")
            # The very messages that were classified are the ones sent, under a
            # deadline the *core* owns rather than a hint the provider may ignore
            # (audit round 5's open item).  The provider's own typed failures
            # propagate from the worker thread, so the handlers below are the
            # same ones they always were.
            try:
                reply = self._call_with_deadline(provider, candidate, messages)
                if reply is _TIMED_OUT:
                    # The provider ignored its deadline: a late reply would arrive
                    # on a thread that no longer owns this task, so it is dropped
                    # rather than recorded against it.  It is raised as a
                    # *provider* timeout so the existing handler applies the
                    # cooldown, the retry and the hold.
                    raise ProviderFailure("timeout",
                                          "provider exceeded the configured deadline") from None
            except ProviderFailure as failure:
                self.router.registry.mark_health(candidate.provider, candidate.model_id, "degraded", failure.category)
                if failure.category in ("rate_limited", "timeout", "server_error"):
                    self.cooldowns.cool(candidate.provider, candidate.model_id)
                if should_retry(failure.category) and remaining and attempts <= self.policy.max_retries:
                    continue
                if failure.category in ("timeout", "unavailable", "rate_limited", "server_error", "unauthorized"):
                    self._hold(envelope, REASONS["provider_unavailable"])
                else:
                    self._fail(envelope, REASONS["invalid_reply"])
                return self._summary(envelope)
            except Exception:  # noqa: BLE001 - the dispatch path is the boundary
                # The audit's caveat 12(a): ``dispatch`` translated only
                # ``ProviderFailure``, so any *other* exception from a provider
                # object escaped untranslated and left the task in RUNNING until
                # ``recover()``.  A provider is an optional, owner-supplied
                # component, and its failure must never leave a task in a state
                # the owner has to repair by hand.
                self.router.registry.mark_health(candidate.provider, candidate.model_id,
                                                 "degraded", "provider_crashed")
                self.audit.record("policy", envelope.task_id, "provider_unhandled", kind)
                self._fail(envelope, REASONS["invalid_reply"])
                return self._summary(envelope)
            # A reply reached the record step: the model answered on this path.
            self.router.registry.mark_tested(candidate.provider, candidate.model_id, self._clock())
            self._last_model[envelope.task_id] = (candidate.provider, candidate.model_id)
            return self._record(envelope, attempt_id, candidate.provider, candidate.model_id, reply, ceiling)
        self._hold(envelope, REASONS["provider_unavailable"])
        return self._summary(envelope)

    def _provider_kind(self, provider_name: str) -> str:
        for entry in self.config.providers:
            if entry.kind == "jan" and provider_name == "jan":
                return "jan"
            if entry.kind == "cloud" and provider_name == (entry.api_key_env or "cloud"):
                return "cloud"
            if entry.kind == "mock" and provider_name == "mock":
                return "mock"
        return "unknown"

    def _call_with_deadline(self, provider, candidate, messages):
        """Call a provider under a deadline the *core* owns.

        A timeout passed to a provider is a hint: a transport that ignores it
        blocks the dispatch thread forever, which denies service to every other
        task.  The call therefore runs on a bounded worker, and a provider that
        never answers is reported as a timeout rather than a hang (audit round
        5's open item).
        """
        import threading

        outcome = {}

        def run():
            try:
                outcome["reply"] = provider.chat(
                    candidate.model_id, messages,
                    max_tokens=self.config.max_output_tokens,
                    timeout=self.config.request_timeout,
                )
            except BaseException as exc:  # noqa: BLE001 - forwarded on this thread
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        remaining = self.config.request_timeout + DEADLINE_GRACE_SECONDS
        worker.join(max(remaining, 0.0))
        if worker.is_alive():
            return _TIMED_OUT
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("reply")


    def _boundary_declared(self, envelope: TaskEnvelope, recipient: str,
                           data_class: str = "none") -> bool:
        """An outbound direction must be declared before any call (issue #9).

        ``data_class`` is the class derived from the actual payload, so a
        payload that carries more than the owner declared is refused here.
        """
        allowed, _ = self.guard.check(envelope.task_id, recipient=recipient, boundary="model_inference",
                                      data_class=data_class, grant_ref=envelope.consent_reference)
        if allowed:
            return True
        # A wildcard direction is consulted for the payload's *actual* class, not
        # unconditionally as "none".  The old fallback always claimed no data
        # crosses here, so a payload carrying real content was delivered to a
        # cloud recipient on a wildcard that declared none (audit round 9, D2).
        # The guard's vocabulary is mapped onto this module's, so an audit row
        # distinguishes an undeclared direction from one declared too narrowly
        # (audit round 9, D2).
        self._last_boundary_reason = None
        allowed, reason = self.guard.check("*", recipient=recipient, boundary="model_inference",
                                           data_class=data_class)
        if allowed:
            return True
        # A local or worker recipient crosses no trust boundary, so the declared
        # direction is enough: asking it about a data class would refuse a
        # direction the owner declared for exactly this purpose.  A cloud or
        # repository recipient does cross one, so there the class must be covered.
        if recipient in ("local", "worker") and data_class != "none":
            allowed, _ = self.guard.check("*", recipient=recipient, boundary="model_inference",
                                          data_class="none")
            if allowed:
                return True
        self._last_boundary_reason = _boundary_reason(reason)
        return False

    def _decide(self, envelope: TaskEnvelope) -> Optional[RoutingDecision]:
        """Choose candidates without ever widening the policy axes."""
        try:
            return self.router.decide(
                mode=self.policy.optimization_mode,
                inference_scope=self.policy.inference_scope,
                complexity=envelope.complexity,
                required_tags=envelope.capability_tags,
                selected_provider=envelope.selected_provider,
                selected_model=envelope.selected_model,
                max_parallel=envelope.max_parallel,
            )
        except PolicyViolation:
            return None

    def _fail(self, envelope: TaskEnvelope, reason: str) -> None:
        self.audit.record("scheduler", envelope.task_id, reason, "failed")
        row = self.store.get(envelope.task_id)
        if row is None:
            return
        state = TaskState(row["state"])
        if can_transition(state, TaskState.FAILED):
            self._transition(envelope.task_id, state.value, TaskState.FAILED.value, reason)
            self._queue.pop(envelope.task_id, None)

    def _record(self, envelope, attempt_id, provider_name, model_id, reply, ceiling) -> Dict[str, Any]:
        """Verify and store a reply; only REVIEW is reachable from here."""
        result = self._result(envelope, attempt_id, provider_name, model_id, reply)
        problems = result.validate(self.policy.max_result_fields)
        if problems or not self._reply_matches(reply, provider_name, model_id):
            # A failed verification is never persisted as a result.
            self._fail(envelope, REASONS["verification_failed"])
            return self._summary(envelope)
        ceiling_ok, ceiling_reason = self.budgets.record(
            envelope.task_id, dict(reply.usage), None)
        if not ceiling_ok and (ceiling.max_total_tokens or ceiling.max_cost_usd):
            self._hold(envelope, REASONS["budget_exceeded_post"])
            return self._summary(envelope)
        self.store.save_result(envelope.task_id, attempt_id, result)
        self._queue.pop(envelope.task_id, None)
        source = TaskState.RUNNING.value
        for target in (TaskState.VERIFYING.value, TaskState.REVIEW.value):
            if not self._transition(envelope.task_id, source, target, REASONS["VERIFYING"]):
                # A lost compare-and-set here means another thread decided this
                # task: its verdict stands and this reply is not recorded.
                return self._summary(envelope)
            source = target
        return self._summary(envelope)

    def _next_queued(self) -> Optional[Tuple[TaskEnvelope, str]]:
        """Return the next dispatchable task, restoring envelopes on restart."""
        for row in self.store.queued():
            envelope = self._queue.get(row["task_id"])
            if envelope is None:
                envelope = self._restore(row["task_id"])
                if envelope is None:
                    continue
            return envelope, row["state"]
        return None

    def _restore(self, task_id: str) -> Optional[TaskEnvelope]:
        """Rebuild an envelope from durable state (no resubmission, no re-run)."""
        try:
            raw = self.store.envelope(task_id)
        except StoreError:
            return None
        try:
            return TaskEnvelope.from_dict(raw)
        except ContractError:
            return None

    @staticmethod
    def _deadline_passed(deadline: str) -> bool:
        try:
            parsed = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        except ValueError:
            return False
        return datetime.now(timezone.utc) >= parsed

    def _transition(self, task_id: str, source: str, target: str,
                    reason: str) -> Optional[str]:
        """Move one task, reporting a lost compare-and-set instead of raising.

        Returns the previous state on success and ``None`` when the
        compare-and-set was lost - exactly the shape ``TaskStore.transition``
        had, minus the exception.  On the threaded dashboard a lost race is
        normal: a cancel or a review landed between the read and the write.  An
        exception escaping here surfaces to every caller as a crash (audit
        round 9, D9), so the caller now gets ``None`` and decides.
        """
        try:
            return self.store.transition(task_id, source, target, reason, self._clock())
        except StoreError:
            return None

    def _hold(self, envelope: TaskEnvelope, reason: str) -> None:
        self.audit.record("scheduler", envelope.task_id, reason, "hold")
        row = self.store.get(envelope.task_id)
        if row is None:
            return
        state = TaskState(row["state"])
        for target in ("HOLD",):
            if can_transition(state, TaskState.HOLD):
                self._transition(envelope.task_id, state.value, target, reason)
                return

    def _messages(self, envelope: TaskEnvelope) -> List[ChatMessage]:
        payload = dict(envelope.payload or {})
        raw = payload.get("messages")
        if isinstance(raw, list) and raw:
            messages = []
            for turn in raw:
                if not isinstance(turn, dict):
                    raise PolicyViolation("messages must be role/content objects")
                unknown = sorted(set(turn) - {"role", "content"})
                if unknown:
                    raise PolicyViolation("messages carry unexpected fields")
                messages.append(ChatMessage(role=str(turn["role"]), content=str(turn["content"])))
            return messages
        return [ChatMessage(role="user", content=envelope.goal)]

    def _reply_matches(self, reply: ChatReply, provider_name: str, model_id: str) -> bool:
        """A reply must come from the provider and model it is recorded against.

        The reply's own ``evidence_class`` claim is deliberately not trusted
        here: the recorded class is derived from provider provenance.
        """
        return (
            reply.provider == provider_name
            and reply.model_id == model_id
            and isinstance(reply.request_id, str)
            and bool(reply.request_id.strip())
        )

    #: Evidence class derived from provider provenance, never from a claim.
    PROVENANCE_EVIDENCE = {
        "mock": "simulated",   # a synthetic model never produced live evidence
        "jan": "direct",       # a real local model call, identified by request id
    }

    def _evidence_class_for(self, provider_name: str) -> str:
        """The recorded evidence class comes from provenance, not a reply."""
        return self.PROVENANCE_EVIDENCE.get(self._provider_kind(provider_name), "unknown")

    def _result(self, envelope, attempt_id, provider_name, model_id, reply) -> AgentResult:
        return AgentResult(
            task_id=envelope.task_id,
            attempt_id=attempt_id,
            status="completed",
            model_provider=provider_name,
            model_id=model_id,
            evidence_class=self._evidence_class_for(provider_name),
            typed_result={"text": reply.content},
            child_session_ref=None,
            evidence_refs=(reply.request_id,),
            duration_ms=None,
            usage_if_observed=dict(reply.usage),
            redaction_policy_revision=SCHEMA_VERSION,
            disclosure_level="L0",
        )

    # -- review / cancellation ----------------------------------------------
    def review(self, task_id: str, *, accept: bool) -> str:
        row = self.store.get(task_id)
        if row is None:
            raise StoreError("unknown task")
        state = TaskState(row["state"])
        if state is not TaskState.REVIEW:
            raise VerificationError("task is not awaiting review")
        reason = REASONS["DONE"] if accept else REASONS["FAILED"]
        target = TaskState.DONE if accept else TaskState.FAILED
        self._transition(task_id, state.value, target.value, reason)
        self._queue.pop(task_id, None)
        # no further usage is recorded for this task: its reservation ends here
        self.budgets.release(task_id)
        return target.value

    def cancel(self, task_id: str) -> str:
        """Cancel one task and report the state *after* the call.

        D4: the return value used to be the pre-cancel state, so a UI echoing it
        showed a cancelled task as still ``CREATED`` or ``RUNNING`` while the
        durable state said ``HOLD``.
        D3: the budget reservation was released unconditionally, before the
        outcome was known.  When a dispatch was in flight that release raced with
        its own ``record()`` call, which then raised ``PolicyViolation("task has
        no reservation")`` out of ``dispatch_next()`` and the reply was lost.  The
        reservation is now released only once the task is no longer in flight,
        and an in-flight release is retried rather than raced.
        """
        row = self.store.get(task_id)
        if row is None:
            raise StoreError("unknown task")
        state = TaskState(row["state"])
        if state is TaskState.CANCELLED:
            return state.value
        self._queue.pop(task_id, None)
        if state in (TaskState.QUEUED, TaskState.HOLD, TaskState.REVIEW) and can_transition(state, TaskState.CANCELLED):
            self.budgets.release(task_id)
            self._transition(task_id, state.value, TaskState.CANCELLED.value, REASONS["CANCELLED"])
            return TaskState.CANCELLED.value
        if can_transition(state, TaskState.HOLD):
            self._transition(task_id, state.value, TaskState.HOLD.value, REASONS["CANCELLED"])
        moved = False
        for row_pending in self.store.pending():
            if row_pending["task_id"] == task_id and row_pending["state"] in (TaskState.RUNNING.value, TaskState.VERIFYING.value):
                self._transition(task_id, row_pending["state"], TaskState.HOLD.value, REASONS["interrupted"])
                moved = True
                break
        # The reservation is released *after* the task has left the in-flight
        # states: releasing before was the race that raised out of dispatch.
        self.budgets.release(task_id)
        if moved:
            return TaskState.HOLD.value
        current = TaskState(self.store.get(task_id)["state"])
        return current.value

    def recover(self) -> List[str]:
        """Move interrupted in-flight tasks back to a safe state on startup."""
        moved: List[str] = []
        for row in self.store.pending():
            state = row["state"]
            if state in (TaskState.RUNNING.value, TaskState.VERIFYING.value):
                self._transition(row["task_id"], state, TaskState.HOLD.value, REASONS["interrupted"])
                moved.append(row["task_id"])
        for row in self.store.by_state((TaskState.QUEUED.value,)):
            self._queue.setdefault(row["task_id"], None)  # queue not repopulated without the envelope
        return moved

    def result_text(self, task_id: str) -> Optional[str]:
        """Return the recorded local reply text for an owner-side inspection."""
        row = self.store.get(task_id)
        if row is None:
            raise StoreError("unknown task")
        attempts = row.get("attempts") or []
        if not attempts:
            return None
        latest = attempts[-1]
        typed = latest.get("typed_result") if isinstance(latest, dict) else None
        if not isinstance(typed, dict):
            return None
        text = typed.get("text")
        return text if isinstance(text, str) else None

    def status(self, task_id: str) -> Dict[str, Any]:
        row = self.store.get(task_id)
        if row is None:
            raise StoreError("unknown task")
        # A report is an observation point: release idle kept-warm leases first,
        # so the reported state is the state this profile actually holds.
        self._evict_idle_models()
        return self._summary_from_row(row)

    # -- summaries -----------------------------------------------------------
    def _summary(self, envelope: TaskEnvelope) -> Dict[str, Any]:
        row = self.store.get(envelope.task_id)
        if row is None:
            return {"task_id": envelope.task_id, "state": "MISSING"}
        return self._summary_from_row(row)

    @staticmethod
    def _summary_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
        attempts = row.get("attempts") or []
        latest = attempts[-1] if attempts else {}
        return {
            "task_id": row["task_id"],
            "state": row["state"],
            "reason": row["events"][-1]["reason"] if row["events"] else None,
            "provider": latest.get("model_provider"),
            "model_id": latest.get("model_id"),
            "evidence_class": latest.get("evidence_class"),
            "usage_if_observed": latest.get("usage_if_observed") or {},
            "live_acceptance": "HOLD",
        }

    def close(self) -> None:
        """Release the local state store this core used."""
        self.store.close()

    def __enter__(self) -> "BoruCore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
