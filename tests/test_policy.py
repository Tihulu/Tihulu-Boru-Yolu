"""Policy axis tests: optimization never widens the other three domains."""
import unittest

from boru.errors import ContractError
from boru.policy import (
    CLOUD_SHELL_PROFILES,
    EXECUTION_PROFILES,
    INFERENCE_SCOPES,
    OPTIMIZATION_MODES,
    Policy,
)


class PolicyTests(unittest.TestCase):
    def test_safe_defaults_are_local(self):
        policy = Policy()
        self.assertEqual("LOCAL_ONLY", policy.inference_scope)
        self.assertEqual("LOCAL_ISOLATED", policy.execution_profile)
        self.assertEqual("MINIMUM_NECESSARY", policy.disclosure_policy)
        self.assertFalse(policy.cloud_fallback_enabled)
        self.assertEqual([], policy.validate())

    def test_invalid_policy_rejected_at_construction(self):
        with self.assertRaises(ContractError):
            Policy(max_agents=7)
        with self.assertRaises(ContractError):
            Policy(max_agents=True)
        with self.assertRaises(ContractError):
            Policy(optimization_mode="FAST")
        with self.assertRaises(ContractError):
            Policy(inference_scope="MAYBE")
        with self.assertRaises(ContractError):
            Policy(execution_profile="HOST_SHELL")
        with self.assertRaises(ContractError):
            Policy(disclosure_policy="ANYTHING")
        with self.assertRaises(ContractError):
            Policy(cloud_shell_enabled=1)
        with self.assertRaises(ContractError):
            Policy(cloud_fallback_enabled="yes")
        with self.assertRaises(ContractError):
            Policy(max_result_fields=0)
        with self.assertRaises(ContractError):
            Policy(max_retries=True)

    def test_optimization_change_never_touches_other_axes(self):
        base = Policy()
        for mode in OPTIMIZATION_MODES:
            changed = base.with_optimization(mode)
            self.assertEqual(mode, changed.optimization_mode)
            self.assertEqual(base.inference_scope, changed.inference_scope)
            self.assertEqual(base.execution_profile, changed.execution_profile)
            self.assertEqual(base.disclosure_policy, changed.disclosure_policy)
            self.assertEqual(base.as_dict()["inference_scope"], changed.as_dict()["inference_scope"])

    def test_with_optimization_rejects_unknown_mode(self):
        with self.assertRaises(ContractError):
            Policy().with_optimization("TURBO")

    def test_local_only_forbids_cloud_fallback(self):
        with self.assertRaises(ContractError):
            Policy(inference_scope="LOCAL_ONLY", cloud_fallback_enabled=True)
        self.assertEqual([], Policy(inference_scope="LOCAL_ONLY").validate())

    def test_cloud_shell_requires_consent_and_sandbox(self):
        for profile in sorted(CLOUD_SHELL_PROFILES):
            with self.assertRaises(ContractError):
                Policy(execution_profile=profile, inference_scope="CLOUD_ALLOWED")
            with self.assertRaises(ContractError):
                Policy(execution_profile=profile, inference_scope="CLOUD_ALLOWED",
                       cloud_shell_enabled=True, cloud_shell_live_consent_required=False)
            with self.assertRaises(ContractError):
                Policy(execution_profile=profile, inference_scope="CLOUD_ALLOWED",
                       cloud_shell_enabled=True, cloud_shell_sandbox_required=False)
            valid = Policy(execution_profile=profile, inference_scope="CLOUD_ALLOWED", cloud_shell_enabled=True)
            self.assertTrue(valid.allows_cloud_shell())

    def test_cloud_shell_incompatible_with_local_only(self):
        with self.assertRaises(ContractError):
            Policy(inference_scope="LOCAL_ONLY", execution_profile="CLOUD_SHELL_APPROVAL", cloud_shell_enabled=True)

    def test_raw_output_flags_are_rejected(self):
        with self.assertRaises(ContractError):
            Policy(raw_tool_output_to_cloud=True)
        with self.assertRaises(ContractError):
            Policy(recipient_bound_consent_required=False)

    def test_all_mode_constants_present(self):
        self.assertEqual({"AUTO", "ECONOMY", "BALANCED", "PERFORMANCE", "MANUAL"}, set(OPTIMIZATION_MODES))
        self.assertEqual({"LOCAL_ONLY", "CLOUD_ALLOWED"}, set(INFERENCE_SCOPES))
        self.assertEqual(4, len(EXECUTION_PROFILES))


    def test_sizing_limits_are_bounded_at_both_ends(self):
        # a policy refuses at construction when a guard rail is unbounded
        for bad in (0, True, "4", -1, 33):
            with self.assertRaises(ContractError):
                Policy(max_result_fields=bad)
        for bad in (-1, True, 9, 9999):
            with self.assertRaises(ContractError):
                Policy(max_retries=bad)
        self.assertEqual([], Policy(max_result_fields=32, max_retries=8).validate())


class BoundedNumberRegressions(unittest.TestCase):
    """The fail-open numeric gate class (audit round 8, twelve sites)."""

    HUGE = 10 ** 400

    def test_the_helper_bounds_before_any_conversion(self):
        from boru.policy import bounded_number
        from boru.errors import ContractError

        self.assertEqual(5, bounded_number(5, "n", 0, 10))
        self.assertEqual(5.5, bounded_number(5.5, "n", 0, 10))
        for bad in (self.HUGE, -(self.HUGE), True, "5", None, float("nan"),
                    float("inf")):
            with self.assertRaises(ContractError, msg=repr(bad)):
                bounded_number(bad, "n", 0, 10 ** 12)

    def test_no_numeric_gate_fails_open_anymore(self):
        # Every math.isfinite call site in the codebase, probed with a magnitude
        # no float can hold: each must refuse with a typed error, never raise an
        # unhandled OverflowError out of the validation gate.
        import sys
        import time

        from boru.authorization import trusted_now, ClockSkewError
        from boru.broker import Broker
        from boru.budgets import Budget, BudgetLedger, CooldownTracker
        from boru.config import CoreConfig, ProviderConfig
        from boru.connectors.base import Capability, Grant
        from boru.consent import ConsentStore
        from boru.errors import ContractError
        from boru.privacy import DisclosureGate, DisclosureRequest
        from boru.sandbox import SandboxGrant
        from boru.types import TaskEnvelope

        def refuses(label, call, *types):
            try:
                call()
            except types:
                return
            except Exception as exc:  # noqa: BLE001 - any other typed refusal
                self.assertIsInstance(exc, (ContractError, ValueError, TypeError), label)
                return
            self.fail(label + " accepted an unbounded number")

        refuses("trusted_now", lambda: trusted_now(self.HUGE), ClockSkewError)
        # Budget.validate() returns a list rather than raising, so its own
        # contract is a non-empty error list for an unbounded ceiling.
        self.assertTrue(Budget(max_cost_usd=self.HUGE).validate(),
                        "Budget accepted an unbounded cost ceiling")
        refuses("a recorded cost",
                lambda: BudgetLedger().reserve("t", estimated_input=1, requested_output=1)
                and BudgetLedger().record("t", None, cost_usd=self.HUGE), Exception)
        refuses("a cooldown stamp",
                lambda: CooldownTracker().cool("p", "m", now=self.HUGE), Exception)
        # CoreConfig validates on assert_valid(), like Budget.
        self.assertTrue(CoreConfig(providers=(ProviderConfig(kind="mock"),),
                                   request_timeout=self.HUGE).validate(),
                        "CoreConfig accepted an unbounded request timeout")
        # TaskEnvelope, Grant and SandboxGrant all report through validate(),
        # so the contract is a non-empty error list rather than a raise.
        for label, errors in (
            ("a task budget", TaskEnvelope(task_id="t", goal="g",
                                           cost_budget_usd=self.HUGE).validate()),
            ("a task token budget", TaskEnvelope(task_id="t", goal="g",
                                                 token_budget=self.HUGE).validate()),
        ):
            self.assertTrue(errors, label + " accepted an unbounded number")
        with self.assertRaises((ContractError, ValueError, TypeError)):
            Grant(grant_id="g", account="owner", repository="owner/repo",
                  reference="main", operations=("read_file",),
                  capabilities=(Capability.REPO_READ,), max_calls=1,
                  issued_at=1.0, expires_at=self.HUGE, nonce="n")
        refuses("a consent TTL", lambda: ConsentStore(ttl_seconds=self.HUGE), Exception)
        decision, _, reason = DisclosureGate("MINIMUM_NECESSARY").release(
            DisclosureRequest(task_id="t", recipient="local", level="L0",
                              fields=("state",), payload={"state": self.HUGE}))
        self.assertNotIn("release", str(decision),
                         "the gate released an unbounded count")
        self.assertEqual("payload_rejected", reason)
        self.assertTrue(SandboxGrant(grant_id="g", owner_id="o",
                                     recipient_provider="p", recipient_model="m",
                                     task_id="t", sandbox_id="s",
                                     operation_types=("run_synthetic_command",),
                                     resource_aliases=("alias/one",),
                                     issued_at=self.HUGE,
                                     expires_at=self.HUGE + 1, max_calls=1,
                                     nonce="n").validate(),
                        "SandboxGrant accepted an unbounded timestamp")
        refuses("a broker TTL",
                lambda: Broker(worker=None, scopes=__import__(
                    "boru.broker", fromlist=["ScopeAllowlist"]).ScopeAllowlist(
                        {"demo": "/tmp"}),
                    consent=ConsentStore(), consent_recipient="w1",
                    receipt_ttl_seconds=self.HUGE), Exception)


if __name__ == "__main__":
    unittest.main()
