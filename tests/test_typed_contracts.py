"""Typed contract tests: unknown fields and private fields cannot pass."""
import unittest

from boru.errors import ContractError
from boru.policy import Policy
from boru.types import AgentResult, TaskEnvelope


class TaskEnvelopeTests(unittest.TestCase):
    def test_minimal_envelope_valid(self):
        envelope = TaskEnvelope(task_id="t1", goal="ping")
        self.assertEqual([], envelope.validate())
        self.assertEqual("LOCAL_ONLY", envelope.inference_scope)

    def test_unknown_and_missing_fields_rejected(self):
        with self.assertRaises(ContractError):
            TaskEnvelope.from_dict({"task_id": "t", "goal": "g", "extra": 1})
        with self.assertRaises(ContractError):
            TaskEnvelope.from_dict({"task_id": "t"})
        with self.assertRaises(ContractError):
            TaskEnvelope.from_dict(["not", "a", "mapping"])

    def test_bad_scalars_rejected(self):
        for bad in (
            {"max_attempts": True},
            {"max_parallel": 0},
            {"priority": "high"},
            {"token_budget": -1},
            {"token_budget": True},
            {"cost_budget_usd": float("nan")},
            {"capability_tags": "text"},
            {"capability_tags": ("ok", "")},
            {"schema_version": 99},
        ):
            envelope = TaskEnvelope(task_id="t", goal="g", **bad)
            self.assertTrue(envelope.validate(), bad)
        self.assertTrue(TaskEnvelope(task_id="t", goal="   ").validate())

    def test_private_payload_fields_rejected(self):
        for key in ("raw_stdout", "environment", "api_key", "directory_listing", "file_contents"):
            envelope = TaskEnvelope(task_id="t", goal="g", payload={key: "x"})
            self.assertTrue(envelope.validate(), key)

    def test_deadline_validation(self):
        self.assertEqual([], TaskEnvelope(task_id="t", goal="g", deadline="2030-01-01T00:00:00Z").validate())
        self.assertTrue(TaskEnvelope(task_id="t", goal="g", deadline="2030-01-01T00:00:00").validate())
        self.assertTrue(TaskEnvelope(task_id="t", goal="g", deadline="nope").validate())
        self.assertTrue(TaskEnvelope(task_id="t", goal="g", deadline="x" * 64).validate())

    def test_selected_model_pairing(self):
        self.assertTrue(TaskEnvelope(task_id="t", goal="g", selected_model="m").validate())
        self.assertEqual([], TaskEnvelope(task_id="t", goal="g", selected_provider="mock",
                                          selected_model="mock-text-v1").validate())

    def test_roundtrip_is_stable(self):
        envelope = TaskEnvelope(task_id="t", goal="g", capability_tags=("text",), deadline="2030-01-01T00:00:00Z")
        restored = TaskEnvelope.from_dict(envelope.to_dict())
        self.assertEqual(envelope.to_dict(), restored.to_dict())

    def test_manual_requires_selection_and_child_keeps_axes(self):
        parent = TaskEnvelope(task_id="p", goal="parent", routing_mode="MANUAL",
                              selected_provider="mock", selected_model="mock-text-v1",
                              inference_scope="LOCAL_ONLY")
        child = parent.child("c", "child")
        self.assertEqual(parent.inference_scope, child.inference_scope)
        self.assertEqual(parent.execution_profile, child.execution_profile)
        self.assertEqual(parent.disclosure_policy, child.disclosure_policy)
        self.assertEqual(parent.routing_mode, child.routing_mode)
        with self.assertRaises(ContractError):
            parent.child("c2", "child", inference_scope="CLOUD_ALLOWED")


class AgentResultTests(unittest.TestCase):
    def _result(self, **overrides):
        base = dict(task_id="t1", attempt_id="a1", status="completed", model_provider="mock",
                    model_id="mock-text-v1", evidence_class="simulated", typed_result={"text": "hi"},
                    usage_if_observed={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})
        base.update(overrides)
        return AgentResult(**base)

    def test_completed_requires_provide_and_model(self):
        self.assertTrue(self._result(model_provider="").validate())
        self.assertTrue(self._result(model_model=None).validate() if False else self._result(model_id="").validate())

    def test_evidence_class_must_be_known(self):
        self.assertTrue(self._result(evidence_class="guessed").validate())

    def test_typed_result_rejects_private_fields(self):
        for key in ("raw_stdout", "environment", "token", "home_path"):
            self.assertTrue(self._result(typed_result={key: "x"}).validate(), key)

    def test_typed_result_size_bounds(self):
        self.assertTrue(self._result(typed_result={"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}).validate(4))
        self.assertEqual([], self._result(typed_result={"a": 1, "b": 2}).validate(4))

    def test_usage_inconsistency_rejected(self):
        from boru.providers.base import ChatReply

        with self.assertRaises(ValueError):
            ChatReply(provider="mock", model_id="m", request_id="r", content="hi", evidence_class="simulated",
                      usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 5})
        with self.assertRaises(ValueError):
            ChatReply(provider="mock", model_id="m", request_id="r", content="hi", evidence_class="simulated",
                      usage={"prompt_tokens": 1})
        with self.assertRaises(ValueError):
            ChatReply(provider="mock", model_id="m", request_id="r", content="hi", evidence_class="live")

    def test_roundtrip_is_stable(self):
        result = self._result()
        self.assertEqual(result.to_dict(), AgentResult.from_dict(result.to_dict()).to_dict())
        with self.assertRaises(ContractError):
            AgentResult.from_dict({"task_id": "t", "attempt_id": "a", "status": "completed", "nope": 1})


class PolicyAlignmentTests(unittest.TestCase):
    def test_policy_and_contract_defaults_agree(self):
        policy = Policy()
        envelope = TaskEnvelope(task_id="t", goal="g")
        self.assertEqual(policy.inference_scope, envelope.inference_scope)
        self.assertEqual(policy.execution_profile, envelope.execution_profile)
        self.assertEqual(policy.disclosure_policy, envelope.disclosure_policy)


class EnvelopePayloadBoundTests(unittest.TestCase):
    """An envelope's payload is bounded like its result is."""

    def envelope(self, payload):
        return TaskEnvelope(task_id="t", goal="g", payload=payload)

    def test_hostile_payloads_are_refused(self):
        for label, payload in (
            ("huge content", {"messages": [{"role": "user", "content": "x" * 20_000_000}]}),
            ("too many messages", {"messages": [{"role": "user", "content": "x"}] * 100}),
            ("unknown payload key", {"messages": [], "extra": 1}),
            ("unknown role", {"messages": [{"role": "system2", "content": "x"}]}),
            ("extra message field", {"messages": [{"role": "user", "content": "x", "secret": 1}]}),
            ("private key", {"raw_stdout": "x"}),
            ("messages not a list", {"messages": {"role": "user"}}),
        ):
            errors = self.envelope(payload).validate()
            self.assertTrue(errors, label + " must not validate")

    def test_a_well_formed_payload_is_accepted(self):
        for payload in ({}, {"messages": [{"role": "user", "content": "ping"}]},
                       {"messages": [{"role": "system", "content": "rules"},
                                     {"role": "assistant", "content": "ack"}]}):
            self.assertEqual([], self.envelope(payload).validate(), payload)

    def test_core_submission_refuses_an_unbounded_payload(self):
        from boru.config import CoreConfig, ProviderConfig
        from boru.core import BoruCore
        from boru.errors import ContractError

        engine = BoruCore(CoreConfig(providers=(ProviderConfig(kind="mock"),)))
        try:
            with self.assertRaises(ContractError):
                engine.submit(self.envelope(
                    {"messages": [{"role": "user", "content": "x" * 20_000_000}]}))
            engine.submit(self.envelope({"messages": [{"role": "user", "content": "ping"}]}))
        finally:
            engine.close()


class PayloadGateReviewRegressions(unittest.TestCase):
    """The eight findings of the adversarial review of the typed contracts.

    Every test below reproduces a probe the audit ran, in the form that made it
    fail, and pins the fixed behaviour.  Nothing here is a restatement of a
    property already covered above.
    """

    def _result(self, **overrides):
        base = dict(task_id="t1", attempt_id="a1", status="completed", model_provider="mock",
                    model_id="mock-text-v1", evidence_class="simulated", typed_result={"text": "hi"},
                    usage_if_observed={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})
        base.update(overrides)
        return AgentResult(**base)

    # D1 - an out-of-range integer must fail typed, never crash the gate open.
    def test_huge_integer_fails_typed_instead_of_overflow(self):
        for huge in (10 ** 400, -(10 ** 400)):
            for carrier in ("typed_result", "usage_if_observed"):
                with self.assertRaises(ContractError, msg=carrier):
                    self._result(status="failed", **{carrier: {"n": huge}}).assert_valid()
        # the same path through the inbound direction
        with self.assertRaises(ContractError):
            AgentResult.from_dict(dict(task_id="t", attempt_id="a", status="failed",
                                       typed_result={"n": 10 ** 400}))
        self.assertEqual([], self._result(typed_result={"n": 0}).validate())

    # D2 - the private-field gate cannot be laundered.
    def test_laundered_private_keys_are_refused(self):
        for key in ("raw_stdout ", " raw_stdout", "Raw_Stdout", "RAW_STDOUT",
                    "api\u200bkey", "api_key\x00", "access_token", "credential_store",
                    "environment_variables", "home_directory_path", "file_contents_list",
                    "  raw_stderr  "):
            for carrier in ("typed_result", "usage_if_observed"):
                with self.assertRaises(ContractError, msg=repr(key)):
                    self._result(status="failed", **{carrier: {key: "x"}}).assert_valid()
        with self.assertRaises(ContractError):
            self._result(status="failed",
                         typed_result={"meta": {"API\u200bKEY": "x"}}).assert_valid()
        # a legitimate key still passes, including the usage keys the contract
        # itself produces
        self.assertEqual([], self._result().validate())

    # D3 - the inbound result direction is validated like the outbound one.
    def test_result_from_dict_validates_and_refuses_pair_lists(self):
        with self.assertRaises(ContractError):
            AgentResult.from_dict(dict(task_id="t", attempt_id="a", status="completed",
                                       model_provider="mock", model_id="m",
                                       typed_result=[["api_key", "SECRET"]]))
        for bad in (dict(task_id="t", attempt_id="a", status="bogus"),
                    dict(task_id="t", attempt_id="a", status="completed",
                         model_provider="m", model_id="m", schema_version=99),
                    dict(task_id="t", attempt_id="a", status="completed",
                         model_provider="m", model_id="m", disclosure_level="L9"),
                    dict(task_id="t", attempt_id="a", status="completed",
                         model_provider="m", model_id="m", evidence_refs="not-a-list")):
            with self.assertRaises(ContractError, msg=str(bad)):
                AgentResult.from_dict(bad)
        restored = AgentResult.from_dict(self._result().to_dict())
        self.assertEqual(self._result().to_dict(), restored.to_dict())

    # D4 - the inbound envelope direction must not coerce.
    def test_envelope_from_dict_refuses_coercible_fields(self):
        for bad in (dict(task_id="t", goal="g", capability_tags="text"),
                    dict(task_id="t", goal="g", capability_tags=5),
                    dict(task_id="t", goal="g", allowed_agent_ids="a1"),
                    dict(task_id="t", goal="g", payload="ab"),
                    dict(task_id="t", goal="g", payload=[["api_key", "S"]])):
            with self.assertRaises(ContractError, msg=str(bad)):
                TaskEnvelope.from_dict(bad)

    # D5 - the envelope refuses the cross-axis combination it can decide.
    def test_cloud_shell_disclosure_and_remote_selection_refused_together(self):
        with self.assertRaises(ContractError):
            TaskEnvelope(task_id="t", goal="g", inference_scope="CLOUD_ALLOWED",
                         execution_profile="CLOUD_SHELL_TRUSTED").assert_valid()
        with self.assertRaises(ContractError):
            TaskEnvelope(task_id="t", goal="g", disclosure_policy="SCOPED_APPROVED").assert_valid()
        with self.assertRaises(ContractError):
            TaskEnvelope(task_id="t", goal="g", selected_provider="openai",
                         selected_model="gpt-x").assert_valid()
        # a local provider is selectable under LOCAL_ONLY
        self.assertEqual([], TaskEnvelope(
            task_id="t", goal="g", selected_provider="mock",
            selected_model="mock-text-v1").validate())

    # D6 - child() is a gate, not a suggestion.
    def test_child_is_a_validated_gate(self):
        parent = TaskEnvelope(task_id="p", goal="g", requester_identity="owner")
        for bad in (dict(nope=1), dict(token_budget=-5), dict(priority=10 ** 30),
                    dict(parent_task_id="elsewhere"), dict(requester_identity="someone-else"),
                    dict(consent_reference="forged"), dict(payload={"api_key": "x"})):
            with self.assertRaises(ContractError, msg=str(bad)):
                parent.child("c", "g", **bad)
        child = parent.child("c", "g")
        self.assertEqual("p", child.parent_task_id)
        self.assertEqual("owner", child.requester_identity)
        with self.assertRaises(ContractError):
            TaskEnvelope(task_id="p", goal="g", token_budget=100).child("c", "g", token_budget=200)
        restricted = TaskEnvelope(task_id="p", goal="g", allowed_agent_ids=("a1", "a2"))
        self.assertEqual(("a1", "a2"), restricted.child("c", "g").allowed_agent_ids)

    # D7 - every field is bounded and typed.
    def test_unbounded_and_untyped_fields_are_refused(self):
        base = dict(task_id="t", goal="g")
        for bad in (dict(task_id="x" * 10 ** 6), dict(goal="x" * 10 ** 6),
                    dict(requester_identity="x" * 10 ** 6),
                    dict(idempotency_key="x" * 10 ** 6),
                    dict(workflow_revision="not-an-int"),
                    dict(parent_task_id={"o": 1}), dict(priority=10 ** 30),
                    dict(max_parallel=10 ** 30), dict(max_attempts=10 ** 30),
                    dict(token_budget=10 ** 30), dict(cost_budget_usd=10.0 ** 30)):
            base.update(bad)
            with self.assertRaises(ContractError, msg=str(bad)):
                TaskEnvelope(**base).assert_valid()
        for bad in (dict(evidence_refs=[{"a": 1}, None, 12]),
                    dict(duration_ms=-10 ** 30),
                    dict(duration_ms="soon"),
                    dict(child_session_ref="x" * 500),
                    dict(authorization_receipt_id={"id": 1})):
            with self.assertRaises(ContractError, msg=str(bad)):
                self._result(status="failed", **bad).assert_valid()
        self.assertEqual([], self._result(status="failed", duration_ms=None).validate())

    # D8 - a tightened policy survives a save/load cycle.
    def test_policy_projection_is_not_lossy(self):
        from boru.config import CoreConfig, ProviderConfig

        config = CoreConfig(providers=(ProviderConfig(kind="mock"),), policy=Policy(
            max_agents=1, max_retries=0, max_result_fields=1))
        back = CoreConfig.from_dict(config.to_dict())
        self.assertEqual(1, back.policy.max_agents)
        self.assertEqual(0, back.policy.max_retries)
        self.assertEqual(1, back.policy.max_result_fields)

    # D9 - axis identity is not a caller-supplied comparison.
    def test_hostile_string_subclass_cannot_answer_two_axes(self):
        class Dual(str):
            def __eq__(self, other):
                return other == "CLOUD_ALLOWED" and str.__eq__(self, "LOCAL_ONLY")

            def __hash__(self):
                return str.__hash__(self)

        with self.assertRaises(ContractError):
            Policy(inference_scope=Dual("LOCAL_ONLY"))
        self.assertEqual([], Policy(inference_scope="LOCAL_ONLY").validate())


if __name__ == "__main__":
    unittest.main()

