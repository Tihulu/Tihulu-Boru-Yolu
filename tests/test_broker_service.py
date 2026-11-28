"""Authenticated loopback broker service tests."""
import os
import stat
import tempfile
import time
import unittest

from boru.audit import RejectionLedger
from boru.broker import Broker, ScopeAllowlist, WorkerIdentity
from boru.broker_service import BrokerService, ask
from boru.consent import ConsentStore
from boru.errors import PolicyViolation
from boru.workers import WorkerRegistry

ALIAS = "demo"


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="boru-svc-")
        os.chmod(self.root, stat.S_IRWXU)
        self.worker_dir = os.path.join(self.root, "workers")
        self.alias = os.path.join(self.root, ALIAS)
        os.makedirs(self.worker_dir)
        os.makedirs(self.alias)
        os.chmod(self.worker_dir, stat.S_IRWXU)
        os.chmod(self.alias, stat.S_IRWXU)
        self.registry = WorkerRegistry(self.worker_dir)
        self.registry.create("w1", (ALIAS,))
        self.secret = self.registry.secret_for("w1")
        self.consent = ConsentStore(thread_safe=True)
        self.consent.grant(grant_id="g", recipient="w1", task_id="t1",
                           field_name="probe_path_alias", alias=ALIAS, level="L0",
                           expires_at=time.time() + 60, nonce="n1")
        self.ledger = RejectionLedger()
        self.broker = Broker(worker=WorkerIdentity("w1", scopes=(ALIAS,)),
                             scopes=ScopeAllowlist({ALIAS: self.alias}),
                             consent=self.consent, consent_recipient="w1",
                             worker_secret=self.secret, audit=self.ledger)
        self.service = BrokerService(self.broker, self.registry, "w1", self.secret)
        self.host, self.port = self.service.start()
        self.body = {"operation": "probe_path_alias", "resource_alias": ALIAS,
                     "requester": "owner", "task_id": "t1", "worker": "w1",
                     "fields": ["exists"], "nonce": "n1", "grant_id": "g",
                     "target": ""}

    def tearDown(self):
        self.service.stop()
        self.ledger.close()
        self.consent.close()
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def test_authenticated_worker_is_allowed(self):
        reply = ask(self.service, {"worker_id": "w1", "secret": self.secret, "request": self.body})
        self.assertEqual("allow", reply["decision"])
        self.assertEqual("", reply["reason"])
        # the signed receipt travels with the decision and carries no path
        self.assertEqual("probe_path_alias", reply["receipt"]["operation"])
        self.assertNotIn(self.root, repr(reply["receipt"]))

    def test_wrong_secret_is_denied(self):
        reply = ask(self.service, {"worker_id": "w1", "secret": "not-the-secret",
                                   "request": self.body})
        self.assertEqual("deny", reply["decision"])
        self.assertEqual("worker_invalid", reply["reason"])

    def test_unknown_worker_is_denied(self):
        reply = ask(self.service, {"worker_id": "ghost", "secret": self.secret,
                                   "request": self.body})
        self.assertEqual("deny", reply["decision"])
        self.assertEqual("worker_invalid", reply["reason"])

    def test_revoked_worker_is_denied(self):
        reply = ask(self.service, {"worker_id": "w1", "secret": self.secret, "request": self.body})
        self.assertEqual("allow", reply["decision"])
        self.registry.revoke("w1")
        body = dict(self.body, nonce="n2")
        reply = ask(self.service, {"worker_id": "w1", "secret": self.secret, "request": body})
        self.assertEqual("deny", reply["decision"])
        self.assertEqual("worker_invalid", reply["reason"])

    def test_broker_denial_flows_through(self):
        body = dict(self.body, operation="host_shell")
        reply = ask(self.service, {"worker_id": "w1", "secret": self.secret, "request": body})
        self.assertEqual("deny", reply["decision"])
        self.assertEqual("operation_not_allowed", reply["reason"])

    def test_malformed_payload_is_denied(self):
        reply = ask(self.service, {"worker_id": "w1", "secret": self.secret, "request": "not-a-dict"})
        self.assertEqual("deny", reply["decision"])
        self.assertEqual("malformed_request", reply["reason"])

    def test_public_bind_is_refused(self):
        with self.assertRaises(PolicyViolation):
            BrokerService(self.broker, self.registry, "w1", self.secret, host="0.0.0.0")

    def test_missing_secret_is_refused(self):
        with self.assertRaises(PolicyViolation):
            BrokerService(self.broker, self.registry, "w1", "")


class ServiceWiringRegressions(unittest.TestCase):
    """The two mis-wirings that used to crash the handler thread (finding D7)."""

    def setUp(self):
        import tempfile

        self.root = tempfile.mkdtemp(prefix="boru-svc-")
        os.chmod(self.root, stat.S_IRWXU)
        worker_dir = os.path.join(self.root, "workers")
        os.makedirs(worker_dir)
        os.chmod(worker_dir, stat.S_IRWXU)
        from boru.audit import RejectionLedger
        from boru.broker import Broker, ScopeAllowlist, WorkerIdentity
        from boru.consent import ConsentStore
        from boru.workers import WorkerRegistry

        self.registry = WorkerRegistry(worker_dir)
        self.registry.create("w1", ("demo",))
        self.secret = self.registry.secret_for("w1")
        self.ledger = RejectionLedger()
        thread_safe = ConsentStore(thread_safe=True)
        self.broker = Broker(worker=WorkerIdentity("w1", scopes=("demo",)),
                             scopes=ScopeAllowlist({"demo": self.root}),
                             consent=thread_safe, consent_recipient="w1",
                             registry=self.registry, worker_secret=self.secret,
                             audit=self.ledger)
        self.plain = ConsentStore()

    def tearDown(self):
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def _broker_without_a_thread_safe_store(self):
        from boru.broker import Broker, ScopeAllowlist, WorkerIdentity

        return Broker(worker=WorkerIdentity("w1", scopes=("demo",)),
                      scopes=ScopeAllowlist({"demo": self.root}),
                      consent=self.plain, consent_recipient="w1",
                      registry=self.registry, worker_secret=self.secret,
                      audit=self.ledger)

    def test_a_non_thread_safe_store_is_refused_at_construction(self):
        # The handler runs on its own thread, so the default
        # ``ConsentStore(thread_safe=False)`` raised an uncaught
        # ``sqlite3.ProgrammingError`` and closed the socket with no reply.
        with self.assertRaises(PolicyViolation):
            BrokerService(self._broker_without_a_thread_safe_store(),
                          self.registry, "w1", self.secret)

    def test_a_broker_without_an_in_process_worker_denies(self):
        # ``Broker(worker=None, ...)`` is constructible without a registry, and
        # the service used to reach ``None.scopes`` inside its handler thread.
        # It now refuses to build a service over such a broker.
        from boru.broker import Broker, ScopeAllowlist

        bare_root = tempfile.mkdtemp(prefix="boru-bare-")
        try:
            os.chmod(bare_root, stat.S_IRWXU)
            anonymous = Broker(worker=None,
                               scopes=ScopeAllowlist({"demo": bare_root}),
                               consent=self.plain, consent_recipient="w1")
            with self.assertRaises(PolicyViolation):
                BrokerService(anonymous, self.registry, "w1", self.secret)
        finally:
            import shutil

            shutil.rmtree(bare_root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
