"""CLI tests: bounded output, safe errors and explicit review."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(args):
    return subprocess.run([sys.executable, "-m", "boru"] + args, cwd=REPO, capture_output=True, text=True,
                          timeout=120)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="boru-cli-")
        os.chmod(self.root, stat.S_IRWXU)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_demo_offline(self):
        result = run(["demo"])
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual("REVIEW", payload["state"])
        self.assertEqual("simulated", payload["evidence_class"])
        self.assertEqual("HOLD", payload["live_acceptance"])

    def test_demo_show_text_is_local_only(self):
        result = run(["demo", "--show-text"])
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("text", payload)

    def test_providers_command(self):
        result = run(["providers"])
        self.assertEqual(0, result.returncode, result.stderr)
        providers = json.loads(result.stdout)["providers"]
        self.assertEqual([{"kind": "mock", "models": [], "connection_state": "local"}], providers)

    def test_state_dir_persists_across_invocations(self):
        first = run(["--state-dir", self.root, "demo"])
        self.assertEqual(0, first.returncode, first.stderr)
        second = run(["--state-dir", self.root, "demo"])
        self.assertEqual(1, second.returncode)
        self.assertEqual("store_error", json.loads(second.stdout)["error"])
        self.assertIn("already recorded", json.loads(second.stdout)["detail"])
        status = run(["--state-dir", self.root, "status", "--task-id", "demo-1"])
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertEqual("REVIEW", json.loads(status.stdout)["state"])
        review = run(["--state-dir", self.root, "review", "--task-id", "demo-1", "--accept"])
        self.assertEqual("DONE", json.loads(review.stdout)["state"])
        mode = stat.S_IMODE(os.stat(os.path.join(self.root, "boru-state.sqlite")).st_mode)
        self.assertEqual(0, mode & (stat.S_IRWXG | stat.S_IRWXO))

    def test_run_with_task_file(self):
        task = os.path.join(self.root, "task.json")
        with open(task, "w", encoding="utf-8") as handle:
            json.dump({"task_id": "cli-1", "goal": "synthetic"}, handle)
        result = run(["--state-dir", self.root, "run", "--task", task])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("REVIEW", json.loads(result.stdout)["state"])

    def test_run_rejects_malformed_task_without_traceback(self):
        task = os.path.join(self.root, "task.json")
        with open(task, "w", encoding="utf-8") as handle:
            handle.write("not json")
        result = run(["--state-dir", self.root, "run", "--task", task])
        self.assertEqual(2, result.returncode)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])

    def test_run_rejects_unknown_task_fields(self):
        task = os.path.join(self.root, "task.json")
        with open(task, "w", encoding="utf-8") as handle:
            json.dump({"task_id": "x", "goal": "g", "environment": "HOME"}, handle)
        result = run(["--state-dir", self.root, "run", "--task", task])
        self.assertIn(result.returncode, (1, 2))
        self.assertNotIn("Traceback", result.stderr)

    def test_state_dir_must_exist(self):
        result = run(["--state-dir", os.path.join(self.root, "absent"), "demo"])
        self.assertEqual(2, result.returncode)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])

    def test_cancel_command(self):
        run(["--state-dir", self.root, "demo"])
        result = run(["--state-dir", self.root, "cancel", "--task-id", "demo-1"])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("CANCELLED", json.loads(result.stdout)["state"])

    def test_help_is_available(self):
        result = run(["--help"])
        self.assertEqual(0, result.returncode)
        self.assertIn("demo", result.stdout)


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="boru-cfg-")
        os.chmod(self.root, stat.S_IRWXU)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_example_config_runs(self):
        example = os.path.join(REPO, "examples", "core.example.json")
        result = run(["--config", example, "demo"])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("REVIEW", json.loads(result.stdout)["state"])

    def test_bad_config_is_rejected_safely(self):
        path = os.path.join(self.root, "bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"providers": [{"kind": "jan", "endpoint": "http://example.com/v1", "local_model_ids": ["m"]}]}')
        result = run(["--config", path, "demo"])
        self.assertEqual(2, result.returncode)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])
        self.assertNotIn("Traceback", result.stderr)


class LoginCommandTests(unittest.TestCase):
    """The login surface: catalogue, entry, storage and revocation, via the CLI."""

    def build(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.chmod(root, 0o700)
        return root

    def run_cli(self, *argv):
        import io
        import contextlib

        from boru.cli import main

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(["login"] + list(argv))
        return code, buffer.getvalue()

    def test_list_prints_the_whole_catalogue_and_no_secret(self):
        code, out = self.run_cli("--list")
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual(14, len(payload["providers"]))
        self.assertIn("no browser session", payload["note"])
        for provider in payload["providers"]:
            self.assertNotIn("sk-", str(provider))

    def test_token_env_writes_nothing_and_names_the_variable(self):
        root = self.build()
        code, out = self.run_cli("--provider", "openai", "--token-env",
                                 "OPENAI_API_KEY", "--state-dir", root)
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual("OPENAI_API_KEY", payload["token_env"])
        self.assertEqual("environment variable name only", payload["credential"])
        # the config names the *variable*, never a value
        self.assertEqual({"api_key_env": "OPENAI_API_KEY"},
                         {k: v for k, v in payload["config"].items()
                          if k == "api_key_env"})
        self.assertNotIn("vault_handle", payload["config"])
        # no vault directory was created by a registration that writes nothing
        self.assertEqual([], os.listdir(root))

    def test_store_in_vault_reads_without_echo_and_stores_owner_only(self):
        import stat

        root = self.build()
        from boru import login as login_module

        holder = {}

        def getpass(_prompt):
            return "sk-test-SECRET"

        original = login_module.prompt_secret

        def seam(provider, *, input_fn=None):
            holder["called"] = True
            return "sk-test-SECRET"

        login_module.prompt_secret = seam
        try:
            code, out = self.run_cli("--provider", "deepseek", "--store-in-vault",
                                     "--state-dir", root, "--account", "owner")
        finally:
            login_module.prompt_secret = original
        self.assertEqual(0, code)
        self.assertTrue(holder.get("called"))
        payload = json.loads(out)
        handle = payload["vault_handle"]
        secret_file = os.path.join(payload["vault_dir"], "secrets", handle)
        self.assertEqual(0o600, stat.S_IMODE(os.stat(secret_file).st_mode))
        self.assertNotIn("SECRET", out)

    def test_status_and_revoke_never_carry_a_secret(self):
        root = self.build()
        from boru import login as login_module

        login_module.prompt_secret = lambda provider, *, input_fn=None: "sk-test-SECRET"
        code, out = self.run_cli("--provider", "deepseek", "--store-in-vault",
                                 "--state-dir", root, "--account", "owner")
        self.assertEqual(0, code)
        handle = json.loads(out)["vault_handle"]
        code, out = self.run_cli("--status", "--state-dir", root)
        self.assertEqual(0, code)
        self.assertNotIn("SECRET", out)
        code, out = self.run_cli("--revoke", handle, "--state-dir", root)
        self.assertEqual(0, code)
        self.assertEqual("REVOKED", json.loads(out)["security_level"])

    def test_a_choice_is_required_between_the_two_shapes(self):
        root = self.build()
        code, out = self.run_cli("--provider", "deepseek", "--state-dir", root)
        self.assertEqual(2, code)
        self.assertIn("choose how to register", json.loads(out)["detail"])

    def test_both_shapes_at_once_is_refused(self):
        root = self.build()
        code, out = self.run_cli("--provider", "deepseek", "--token-env", "A",
                                 "--store-in-vault", "--state-dir", root)
        self.assertEqual(2, code)
        self.assertIn("choose one", json.loads(out)["detail"])

    def test_an_unknown_provider_is_refused(self):
        code, out = self.run_cli("--provider", "nope", "--token-env", "A")
        self.assertEqual(2, code)
        self.assertIn("unknown provider", json.loads(out)["detail"])

    def test_a_local_provider_takes_no_credential(self):
        code, out = self.run_cli("--provider", "jan")
        self.assertEqual(0, code)
        self.assertTrue(json.loads(out)["local"])


if __name__ == "__main__":
    unittest.main()


class AuditCommandTests(unittest.TestCase):
    """`boru audit` prints bounded ledger rows and never leaks a path."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="boru-audit-cli-")
        os.chmod(self.root, stat.S_IRWXU)
        self.audit_dir = os.path.join(self.root, "audit")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_audit_requires_a_directory(self):
        result = run(["audit"])
        self.assertEqual(2, result.returncode)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])

    def test_audit_prints_rows(self):
        from boru.audit import RejectionLedger

        os.makedirs(self.audit_dir)
        os.chmod(self.audit_dir, stat.S_IRWXU)
        with RejectionLedger(self.audit_dir) as ledger:
            ledger.record("policy", "task-1", "task_axes_refused", "policy")
            ledger.record("broker", "task-1", "resource_not_declared", "read_file_alias")
        result = run(["audit", "--audit-dir", self.audit_dir, "--limit", "1"])
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual("broker", payload["rejections"][0]["category"])
        self.assertEqual("HOLD", payload["live_acceptance"])
        self.assertNotIn(self.root, result.stdout)

    def test_audit_rejects_a_missing_directory(self):
        result = run(["audit", "--audit-dir", os.path.join(self.root, "absent")])
        self.assertEqual(2, result.returncode)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])

    def test_audit_rejects_a_bad_limit(self):
        os.makedirs(self.audit_dir)
        os.chmod(self.audit_dir, stat.S_IRWXU)
        result = run(["audit", "--audit-dir", self.audit_dir, "--limit", "not-a-number"])
        self.assertEqual(2, result.returncode)
        self.assertIn("limit", json.loads(result.stdout)["detail"])

    def test_audit_is_listed_in_help(self):
        result = run(["--help"])
        self.assertEqual(0, result.returncode)
        self.assertIn("audit", result.stdout)


class PlanAndQueueCommandTests(unittest.TestCase):
    """`boru plan` respects dependencies; `boru queue` lists explicit reviews."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="boru-plan-")
        os.chmod(self.root, stat.S_IRWXU)
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.state)
        os.chmod(self.state, stat.S_IRWXU)
        self.plan_file = os.path.join(self.root, "plan.json")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def plan_args(self):
        return ["--config", os.path.join(REPO, "examples", "core.example.json"),
                "--state-dir", self.state]

    def write_plan(self, agents, goal="synthetic plan"):
        with open(self.plan_file, "w", encoding="utf-8") as handle:
            json.dump({"goal": goal, "agents": agents}, handle)

    def test_plan_runs_only_the_ready_task(self):
        self.write_plan([
            {"agent_id": "w", "task_id": "p1", "capability_tags": ["text"]},
            {"agent_id": "w", "task_id": "p2", "capability_tags": ["text"], "depends_on": ["p1"]},
            {"agent_id": "w", "task_id": "p3", "capability_tags": ["text"], "depends_on": ["p2"]},
        ])
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(["p1"], [entry["task_id"] for entry in payload["plan"]])
        self.assertEqual("REVIEW", payload["plan"][0]["state"])
        self.assertEqual("HOLD", payload["live_acceptance"])
        queue = run(self.plan_args() + ["queue"])
        self.assertEqual(["p1"], [row["task_id"] for row in json.loads(queue.stdout)["awaiting_review"]])

    def test_review_unblocks_the_next_task(self):
        self.write_plan([
            {"agent_id": "w", "task_id": "q1", "capability_tags": ["text"]},
            {"agent_id": "w", "task_id": "q2", "capability_tags": ["text"], "depends_on": ["q1"]},
        ])
        run(self.plan_args() + ["plan", "--file", self.plan_file])
        review = run(self.plan_args() + ["review", "--task-id", "q1", "--accept"])
        self.assertEqual("DONE", json.loads(review.stdout)["state"])
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        payload = json.loads(result.stdout)
        self.assertEqual(["q2"], [entry["task_id"] for entry in payload["plan"]])
        self.assertEqual("REVIEW", payload["plan"][0]["state"])

    def test_bad_plans_are_refused(self):
        self.write_plan([{"agent_id": "w", "task_id": "x", "capability_tags": ["text"]}], goal="")
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        self.assertEqual(2, result.returncode)
        self.assertEqual("configuration_error", json.loads(result.stdout)["error"])
        self.write_plan([{"agent_id": "w", "task_id": "x", "capability_tags": ["text"],
                          "depends_on": ["missing"]}])
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        self.assertEqual(1, result.returncode)
        self.assertEqual("policy_violation", json.loads(result.stdout)["error"])
        self.write_plan([{"agent_id": "w", "task_id": "x", "capability_tags": ["text"],
                          "unknown_field": 1}])
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        self.assertEqual(2, result.returncode)

    def test_malformed_plan_file_is_refused(self):
        with open(self.plan_file, "w", encoding="utf-8") as handle:
            handle.write("not json")
        result = run(self.plan_args() + ["plan", "--file", self.plan_file])
        self.assertEqual(2, result.returncode)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_plan_file_is_refused(self):
        result = run(self.plan_args() + ["plan", "--file", os.path.join(self.root, "absent.json")])
        self.assertEqual(2, result.returncode)

    def test_queue_is_bounded_and_safe(self):
        result = run(self.plan_args() + ["queue"])
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual([], payload["awaiting_review"])
        self.assertEqual("HOLD", payload["live_acceptance"])
