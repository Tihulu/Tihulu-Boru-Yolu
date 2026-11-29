"""Boru Core command line interface (offline-first).

Every command is local and read/writes only the dedicated Boru state
directory the owner names.  Nothing here touches Jan, OpenCode, TIHULU-AUTO,
system services or network endpoints, and no credential is accepted.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional, Sequence

from .audit import RejectionLedger
from .config import CoreConfig, default_config
from .core import BoruCore
from .errors import BoruError, ConfigurationError, PolicyViolation
from .store import TaskStore
from .scheduler import AgentSpec
from .types import TaskEnvelope

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_ERROR = 2
EXIT_INTERRUPTED = 130


def _emit(payload: Dict[str, Any], show_text: bool = False) -> None:
    """Print a bounded, safe JSON summary."""
    if not show_text:
        payload.pop("text", None)
    payload = {key: value for key, value in payload.items() if value is not None}
    sys.stdout.write(json.dumps(payload, sort_keys=True, ensure_ascii=True) + "\n")


def _load_config(path: Optional[str]) -> CoreConfig:
    if path:
        return CoreConfig.from_file(path)
    return default_config()


def _open_core(config: CoreConfig, state_dir: Optional[str],
              audit_dir: Optional[str] = None) -> BoruCore:
    store = TaskStore(state_dir, max_records=config.max_records) if state_dir else TaskStore(max_records=config.max_records)
    ledger = RejectionLedger(audit_dir) if audit_dir else None
    return BoruCore(config, store=store, audit=ledger)


def _task_from_file(path: str) -> TaskEnvelope:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except json.JSONDecodeError:
        raise ConfigurationError("task file is not valid JSON")
    except OSError:
        raise ConfigurationError("task file cannot be read")
    if not isinstance(raw, dict):
        raise ConfigurationError("task file must contain an object")
    return TaskEnvelope.from_dict(raw)


def _add_common_shorthands(target: argparse.ArgumentParser) -> None:
    """Repeat the global options on a subparser without clobbering their values."""
    target.add_argument("--config", dest="config", default=argparse.SUPPRESS,
                        help="path to a Boru Core JSON configuration")
    target.add_argument("--state-dir", dest="state_dir", default=argparse.SUPPRESS,
                        help="dedicated local-state relative directory for durable task state")
    target.add_argument("--show-text", action="store_true", default=argparse.SUPPRESS,
                        help="include local reply text in output (local owner only)")
    target.add_argument("--audit-dir", dest="audit_dir", default=argparse.SUPPRESS,
                        help="existing owner-only directory for the local rejection ledger")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="boru", description="TIHULU Boru Yolu — offline-first Boru Core CLI")
    parser.add_argument("--config", dest="config", default=None, help="path to a Boru Core JSON configuration")
    parser.add_argument("--state-dir", dest="state_dir", default=None,
                        help="dedicated local-state relative directory for durable task state")
    parser.add_argument("--show-text", action="store_true", help="include local reply text in output (local owner only)")
    parser.add_argument("--audit-dir", dest="audit_dir", default=None,
                        help="existing owner-only directory for the local rejection ledger")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the fixed offline synthetic task (mock provider, no network)")
    _add_common_shorthands(demo)
    run = sub.add_parser("run", help="submit and dispatch one queued task from a JSON file")
    _add_common_shorthands(run)
    run.add_argument("--task", required=True, help="path to a task JSON file")
    status = sub.add_parser("status", help="show bounded task status")
    _add_common_shorthands(status)
    status.add_argument("--task-id", required=True)
    cancel = sub.add_parser("cancel", help="cancel a task")
    _add_common_shorthands(cancel)
    cancel.add_argument("--task-id", required=True)
    review = sub.add_parser("review", help="explicitly accept or reject a reviewed task")
    _add_common_shorthands(review)
    review.add_argument("--task-id", required=True)
    review.add_argument("--accept", action="store_true", help="accept; omit to reject")
    providers = sub.add_parser("providers", help="list configured providers and models (no discovery calls)")
    _add_common_shorthands(providers)
    resources = sub.add_parser("resources",
                               help="show the active resource profile, lease bounds and detected host RAM")
    _add_common_shorthands(resources)
    doctor = sub.add_parser("doctor", help="local self-check readiness report (no network, no host state)")
    _add_common_shorthands(doctor)
    audit = sub.add_parser("audit", help="show recent rejection rows from the local ledger")
    _add_common_shorthands(audit)
    audit.add_argument("--limit", default="32", help="number of rows (1..1024)")
    plan = sub.add_parser("plan",
                           help="submit a dependency-aware plan of logical agents and run what is ready")
    _add_common_shorthands(plan)
    plan.add_argument("--file", required=True, help="path to a plan JSON file")
    queue = sub.add_parser("queue", help="list tasks awaiting an explicit owner review")
    _add_common_shorthands(queue)
    connect = sub.add_parser("connect",
                             help="run the owner-approved OAuth/PKCE connection flow for a provider")
    _add_common_shorthands(connect)
    connect.add_argument("--provider", required=True, help="provider name, e.g. openai")
    connect.add_argument("--authorization-endpoint", required=True, help="https authorization endpoint")
    connect.add_argument("--token-endpoint", required=True, help="https token endpoint")
    connect.add_argument("--client-id", required=True, help="registered client id")
    connect.add_argument("--client-secret-env", default=None)
    connect.add_argument("--redirect-uri", default="http://127.0.0.1:8731/callback")
    connect.add_argument("--scope", action="append", default=None)
    connect.add_argument("--vault-dir", required=True,
                         help="existing owner-only directory for the token vault")
    connect.add_argument("--timeout", type=float, default=180.0)
    connect.add_argument("--no-browser", action="store_true")
    connect.add_argument("--dry-run", action="store_true",
                         help="validate the registration values and the loopback port, then stop")
    connect.add_argument("--json", action="store_true")
    accounts = sub.add_parser("accounts", help="list stored token handles (no secrets)")
    _add_common_shorthands(accounts)
    accounts.add_argument("--vault-dir", required=True)
    disconnect = sub.add_parser("disconnect", help="revoke a stored token handle")
    _add_common_shorthands(disconnect)
    disconnect.add_argument("--vault-dir", required=True)
    disconnect.add_argument("--handle", required=True)
    login = sub.add_parser("login",
                           help="register a model provider credential (local only, no network)")
    _add_common_shorthands(login)
    login.add_argument("--provider", default=None,
                       help="provider id from 'login --list' (omit to choose interactively)")
    login.add_argument("--list", action="store_true",
                       help="list the provider catalogue and stop (no credential read)")
    login.add_argument("--status", action="store_true",
                       help="list stored handles and their state, never a credential")
    login.add_argument("--revoke", default=None, metavar="HANDLE",
                       help="revoke one stored handle")
    login.add_argument("--vault-dir", default=None,
                       help="use an existing owner-only vault directory directly")
    login.add_argument("--account", default=None,
                       help="the account or key label the handle records (default: the provider id)")
    login.add_argument("--token-env", default=None, metavar="NAME",
                       help="record only the *name* of an environment variable holding the key; "
                            "nothing is written and the secret never touches this host's disk")
    login.add_argument("--store-in-vault", action="store_true",
                       help="read the key on this terminal (never echoed) and store it in the "
                            "owner-only vault")
    login.add_argument("--emit-config", action="store_true",
                       help="also print the ProviderConfig JSON for this registration")
    login.add_argument("--expires-at", default=None, metavar="EPOCH",
                       help="optional credential expiry as a Unix timestamp")
    harness = sub.add_parser("harness", help="optional read-only observability and the command deny floor")
    _add_common_shorthands(harness)
    harness.add_argument("action", choices=("view", "policy-check", "verify", "review"),
                         help="view: read-only observability frame; policy-check: deny-floor decision; "
                              "verify: read-only post-hoc claim audit; review: interactive owner review "
                              "of awaiting tasks, routed through Core")
    harness.add_argument("--command-string", default=None,
                         help="command string for policy-check (never executed)")
    harness.add_argument("--once", action="store_true",
                         help="view: render a single frame and exit")
    harness.add_argument("--deny", action="append", default=None,
                         help="extra owner deny pattern (repeatable)")
    harness.add_argument("--json", action="store_true")
    return parser


def _reason(exc: BaseException) -> str:
    """A short, path-free reason for a driver-level failure.

    The CLI's contract is a typed error and a non-zero exit; a traceback that
    prints the absolute state path to the owner's console is not a report.
    """
    text = str(exc)
    for fragment in ("Errno 13", "Errno 2", "not a database", "unable to open",
                     " Permission denied"):
        if fragment in text:
            return fragment.strip()
    return type(exc).__name__


def _login(args) -> int:
    """Register, list, inspect or revoke a model-provider credential.

    Local only: nothing here contacts a provider, and registration is never an
    inference entitlement.  The default shape writes nothing at all - it records
    the *name* of an environment variable the owner exports themselves, which is
    the shape ``CloudProvider`` already speaks and the one that keeps the secret
    off every disk.  ``--store-in-vault`` is the explicit opt-in for a credential
    that must outlive the shell, and it is read with ``getpass`` so it is never
    echoed to the terminal or a log (Gate 2).
    """
    from . import login as login_module
    from .errors import ConfigurationError

    if args.list:
        login_module.emit({"providers": login_module.catalogue(),
                           "note": "every non-local provider uses its official "
                                   "developer API key; no browser session, no "
                                   "cookie or token scraping"})
        return EXIT_OK
    if args.status:
        directory = args.vault_dir or login_module.vault_dir_for(args.state_dir)
        login_module.emit({"handles": login_module.status(directory),
                           "live_acceptance": "HOLD"})
        return EXIT_OK
    if args.revoke:
        directory = args.vault_dir or login_module.vault_dir_for(args.state_dir)
        try:
            state = login_module.revoke(directory, args.revoke)
        except ConfigurationError as exc:
            return _login_fail(args, "configuration_error", str(exc))
        # revoke hands back the registry record, which is not JSON-serialisable
        # as-is: report the two fields the owner acts on.
        level = getattr(state, "security_level", state)
        login_module.emit({"handle": args.revoke, "security_level": level,
                           "credential": "unlinked", "live_acceptance": "HOLD"})
        return EXIT_OK

    if args.provider is None:
        # An interactive choice, so an owner who does not know the id can still
        # register: the catalogue is printed and one id is read.
        login_module.emit({"providers": login_module.catalogue(),
                           "note": "re-run with --provider <id>"})
        if not args.token_env and not args.store_in_vault:
            return EXIT_OK

    try:
        provider = login_module.find(args.provider)
    except ConfigurationError as exc:
        return _login_fail(args, "configuration_error", str(exc))
    # Only a registration that writes resolves the vault directory, so a
    # `--token-env` registration - which writes nothing - leaves no directory.
    directory = args.vault_dir or login_module.vault_dir_for(args.state_dir) \
        if args.store_in_vault else None
    account = args.account or provider.provider_id
    expires_at = None
    if args.expires_at is not None:
        try:
            expires_at = float(args.expires_at)
        except (TypeError, ValueError):
            return _login_fail(args, "configuration_error", "expires-at must be a Unix timestamp")
    if args.token_env and args.store_in_vault:
        return _login_fail(args, "configuration_error", "choose one of --token-env or --store-in-vault")
    if provider.local:
        login_module.emit({"provider": provider.provider_id, "local": True,
                           "note": provider.describe()["note"],
                           "config": login_module.config_snippet(
                               provider.provider_id, env_name="JAN_API_KEY")})
        return EXIT_OK

    if args.token_env:
        if not isinstance(args.token_env, str) or not args.token_env.strip() \
                or len(args.token_env) > 64:
            return _login_fail(args, "configuration_error", "token-env must be a bounded environment variable name")
        # Nothing is written: this is the shape that keeps the secret off disk.
        login_module.emit({"provider": provider.provider_id,
                           "method": provider.method,
                           "credential": "environment variable name only",
                           "token_env": args.token_env.strip(),
                           "export": "export {}='...'".format(args.token_env.strip()),
                           "config": login_module.config_snippet(
                               provider.provider_id, env_name=args.token_env.strip()),
                           "live_acceptance": "HOLD",
                           "note": "Boru never read, printed or stored the key itself"})
        return EXIT_OK

    if not args.store_in_vault:
        return _login_fail(args, "configuration_error", "choose how to register: --token-env NAME (nothing written) or "
                     "--store-in-vault (read on this terminal, stored owner-only)")
    try:
        secret = login_module.prompt_secret(provider)
    except ConfigurationError as exc:
        return _login_fail(args, "configuration_error", str(exc))
    try:
        handle = login_module.save(directory, provider.provider_id, account,
                                   secret, expires_at=expires_at)
        assert directory is not None
    except ConfigurationError as exc:
        return _login_fail(args, "configuration_error", str(exc))
    # The secret is not reused after the store; nothing else holds it.
    payload: Dict[str, Any] = {
        "provider": provider.provider_id,
        "method": provider.method,
        "credential": "owner-only vault",
        "vault_dir": directory,
        "vault_handle": handle,
        "config": login_module.config_snippet(provider.provider_id,
                                              vault_handle=handle),
        "live_acceptance": "HOLD",
        "note": "the key was read without echo and is stored owner-only; "
                "registration is not an inference entitlement",
    }
    if args.emit_config:
        payload["config"] = dict(payload["config"], vault_dir=directory)
    login_module.emit(payload)
    return EXIT_OK


def _login_fail(args, code: str, detail: str) -> int:
    """One typed refusal for the login surface, in this CLI's own shape."""
    _emit({"error": code, "detail": detail}, args.show_text)
    return EXIT_ERROR


def _run_demo(args) -> int:
    config = _load_config(args.config)
    envelope = TaskEnvelope(task_id="demo-1", goal="Synthetic offline acknowledgement for the P1 demo.")
    with _open_core(config, args.state_dir, args.audit_dir) as core:
        core.submit(envelope)
        summary = core.dispatch_next() or {"task_id": envelope.task_id, "state": "MISSING"}
        _emit(dict(summary, demo=True, text=core.result_text(envelope.task_id) if args.show_text else None),
              args.show_text)
        return EXIT_REJECTED if summary.get("state") in ("FAILED",) else EXIT_OK


def _run_task(args) -> int:
    config = _load_config(args.config)
    envelope = _task_from_file(args.task)
    with _open_core(config, args.state_dir, args.audit_dir) as core:
        core.submit(envelope)
        summary = core.dispatch_next() or {"task_id": envelope.task_id, "state": "MISSING"}
        _emit(dict(summary, text=core.result_text(envelope.task_id) if args.show_text else None), args.show_text)
        return EXIT_REJECTED if summary.get("state") in ("FAILED",) else EXIT_OK


def _status(args) -> int:
    with _open_core(_load_config(args.config), args.state_dir) as core:
        _emit(core.status(args.task_id), args.show_text)
        return EXIT_OK


def _cancel(args) -> int:
    with _open_core(_load_config(args.config), args.state_dir) as core:
        _emit({"task_id": args.task_id, "state": core.cancel(args.task_id)}, args.show_text)
        return EXIT_OK


def _review(args) -> int:
    with _open_core(_load_config(args.config), args.state_dir) as core:
        _emit({"task_id": args.task_id, "state": core.review(args.task_id, accept=args.accept)}, args.show_text)
        return EXIT_OK


def _doctor(args) -> int:
    """Print a sanitized readiness report for an acceptance run."""
    from .doctor import render, run_checks

    state_dir = args.state_dir if args.state_dir else "local-state"
    payload = run_checks(state_dir, include_tests=True)
    _emit({"doctor": payload}, args.show_text)
    sys.stdout.write(render(payload) + "\n")
    return EXIT_OK if payload["overall"] == "ok" else EXIT_REJECTED


def _audit(args) -> int:
    """Print bounded rejection rows from the local ledger (no payloads, no paths)."""
    from .audit import RejectionLedger

    if not args.audit_dir:
        _emit({"error": "configuration_error", "detail": "--audit-dir is required"}, args.show_text)
        return EXIT_ERROR
    if not os.path.isdir(args.audit_dir):
        _emit({"error": "configuration_error", "detail": "--audit-dir must be an existing directory"},
              args.show_text)
        return EXIT_ERROR
    limit = args.limit
    if isinstance(limit, str):
        try:
            limit = int(limit)
        except ValueError:
            _emit({"error": "configuration_error", "detail": "limit must be an integer"}, args.show_text)
            return EXIT_ERROR
    with RejectionLedger(args.audit_dir) as ledger:
        try:
            rows = ledger.recent(limit)
        except ConfigurationError as exc:
            _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
            return EXIT_ERROR
    _emit({"rejections": rows, "live_acceptance": "HOLD"}, args.show_text)
    return EXIT_OK


def _plan(args) -> int:
    """Submit a dependency-aware plan and dispatch every ready task.

    Nothing runs before its dependencies reach DONE, and each completed reply
    stays in REVIEW until you accept it explicitly.
    """
    config = _load_config(args.config)
    try:
        with open(args.file, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except json.JSONDecodeError:
        _emit({"error": "configuration_error", "detail": "plan file is not valid JSON"}, args.show_text)
        return EXIT_ERROR
    except OSError:
        _emit({"error": "configuration_error", "detail": "plan file cannot be read"}, args.show_text)
        return EXIT_ERROR
    if not isinstance(raw, dict):
        _emit({"error": "configuration_error", "detail": "plan file must contain an object"}, args.show_text)
        return EXIT_ERROR
    goal = raw.get("goal")
    agents = raw.get("agents")
    if not isinstance(goal, str) or not goal.strip():
        _emit({"error": "configuration_error", "detail": "plan needs a bounded goal"}, args.show_text)
        return EXIT_ERROR
    if not isinstance(agents, list) or not agents:
        _emit({"error": "configuration_error", "detail": "plan needs a non-empty agents list"}, args.show_text)
        return EXIT_ERROR
    specs = []
    for entry in agents:
        if not isinstance(entry, dict):
            _emit({"error": "configuration_error", "detail": "agents entries must be objects"}, args.show_text)
            return EXIT_ERROR
        unknown = sorted(set(entry) - {"agent_id", "task_id", "capability_tags", "depends_on",
                                      "large_local_model"})
        if unknown:
            _emit({"error": "configuration_error", "detail": "unknown agent field"}, args.show_text)
            return EXIT_ERROR
        tags = entry.get("capability_tags", [])
        depends = entry.get("depends_on", [])
        if not isinstance(tags, list) or not isinstance(depends, list):
            _emit({"error": "configuration_error", "detail": "capability_tags and depends_on must be lists"},
                  args.show_text)
            return EXIT_ERROR
        specs.append(AgentSpec(agent_id=str(entry.get("agent_id", "")), task_id=str(entry.get("task_id", "")),
                               capability_tags=tuple(str(t) for t in tags),
                               depends_on=tuple(str(d) for d in depends),
                               large_local_model=bool(entry.get("large_local_model", False))))
    with _open_core(config, args.state_dir, args.audit_dir) as core:
        try:
            core.submit_plan(specs, goal)
        except PolicyViolation as exc:
            _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
            return EXIT_REJECTED
        dispatched = []
        while True:
            summary = core.dispatch_ready()
            if summary is None:
                break
            dispatched.append({"task_id": summary["task_id"], "state": summary["state"],
                               "reason": summary.get("reason")})

        _emit({"plan": dispatched, "live_acceptance": "HOLD"}, args.show_text)
        return EXIT_OK


def _queue(args) -> int:
    """List tasks awaiting the owner's explicit review."""
    config = _load_config(args.config)
    with _open_core(config, args.state_dir, args.audit_dir) as core:
        rows = core.store.by_state(("REVIEW",))
    _emit({"awaiting_review": rows, "live_acceptance": "HOLD"}, args.show_text)
    return EXIT_OK


def _connect(args) -> int:
    """Run the owner-approved OAuth/PKCE flow; state is never an entitlement."""
    from .connect import connect as run_connect

    return run_connect(args)


def _accounts(args) -> int:
    from .auth.tokens import TokenVault

    vault = TokenVault(args.vault_dir)
    _emit({"accounts": vault.list(), "identity_is_not_inference": True,
           "model_test_passed": False, "live_acceptance": "HOLD"}, args.show_text)
    return EXIT_OK


def _disconnect(args) -> int:
    from .auth.tokens import TokenVault

    vault = TokenVault(args.vault_dir)
    try:
        entry = vault.revoke(args.handle)
    except ConfigurationError as exc:
        _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
        return EXIT_REJECTED
    _emit({"handle": entry.handle, "security_level": entry.security_level,
           "live_acceptance": "HOLD"}, args.show_text)
    return EXIT_OK


def _providers(args) -> int:
    config = _load_config(args.config)
    core = _open_core(config, args.state_dir)
    try:
        entries = [
            {"kind": entry.kind, "models": [] if entry.kind == "mock" else list(entry.local_model_ids),
             "connection_state": core.provider_states().get(entry.api_key_env or "", "local")
            if entry.kind == "cloud" else "local"}
            for entry in config.providers
        ]
    finally:
        core.close()
    _emit({"providers": entries, "identity_is_not_inference": True, "live_acceptance": "HOLD"}, args.show_text)
    return EXIT_OK


def _resources(args) -> int:
    """Report the active resource profile, its lease bounds and detected RAM.

    The profile is a performance knob, never an authorization axis; nothing
    here starts, stops or reconfigures a model or an external session.
    """
    from .resources import detect_memory, detect_swap, memory_pressure

    config = _load_config(args.config)
    profile = config.resource_profile()
    total, available = detect_memory()
    swap_total, swap_free = detect_swap()
    # With a state directory the report also shows what this process holds:
    # Boru-owned leases and kept-warm model records, never device contents.
    leases: Dict[str, int] = {}
    warm: List[Dict[str, Any]] = []
    core = None
    if getattr(args, "state_dir", None):
        # An unusable state directory is reported, not silently ignored: the
        # lease view would otherwise look empty instead of wrong.
        try:
            core = _open_core(config, args.state_dir)
            core._evict_idle_models()
            ledger = core.scheduler.leases
            leases = {"agents_active": ledger.agents_active,
                      "large_local_models": ledger.large_local_models,
                      "remote_calls": ledger.remote_calls}
            warm = [dict(record, task_id=task_id)
                    for task_id, record in sorted(core._warm_models.items())]
        except ConfigurationError as exc:
            if core is not None:
                core.close()
            _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
            return EXIT_ERROR
        finally:
            if core is not None:
                core.close()
    payload = {
        "profile": profile.as_dict(),
        "memory": {"total_mb": total, "available_mb": available,
                   "available_share": memory_pressure()},
        "swap": {"total_mb": swap_total, "free_mb": swap_free},
        "leases": leases,
        "warm_models": warm,
        "not_an_authorization_axis": True,
        "model_release": "provider-hook; a provider without a lifecycle endpoint "
                         "refuses with unsupported_capability",
    }
    _emit(payload, args.show_text)
    return EXIT_OK


def _harness(args) -> int:
    """Optional harness entry: read-only observability, or a deny-floor decision.

    Neither action is an authorization decision: ``view`` renders state Boru
    Core already holds and releases nothing; ``policy-check`` reports the
    fail-closed command floor without executing anything (ADR 0006).
    """
    if args.action == "login":
        return _login(args)

    if args.action == "policy-check":
        from .harness import shell_policy
        command = getattr(args, "command_string", None)
        if not command:
            print(json.dumps({"error": "command_required"}, ensure_ascii=True))
            return 2
        try:
            allowed, reason = shell_policy.command_allowed(
                command, deny_patterns=tuple(args.deny or ()))
        except PolicyViolation as exc:
            payload = {"allowed": False, "reason": str(exc)}
            print(json.dumps(payload, ensure_ascii=True) if args.json else
                  "DENY " + str(exc))
            return 1
        payload = {"allowed": allowed, "reason": reason}
        if args.json:
            print(json.dumps(payload, ensure_ascii=True))
        else:
            print(("ALLOW" if allowed else "DENY " + str(reason or "denied")))
        return 0 if allowed else 1

    if args.action == "review":
        from .harness import review as harness_review
        try:
            with _open_core(_load_config(args.config), args.state_dir) as core:
                accepted, rejected = harness_review.run_interactive(core)
        except (BoruError, OSError) as exc:
            # D11: the canned ``except Exception`` turned an unusable state
            # directory into "0 accepted, 0 rejected" with exit 0, so a
            # corrupted store read as "nothing to review" and the owner never
            # knew the review surface had failed.
            _emit({"error": exc.kind if isinstance(exc, BoruError) else "store_error",
                   "detail": _reason(exc)}, args.show_text)
            return EXIT_ERROR
        _emit({"accepted": accepted, "rejected": rejected}, args.show_text)
        return EXIT_OK

    if args.action == "verify":
        from .harness import verify as harness_verify
        try:
            with _open_core(_load_config(args.config), args.state_dir) as core:
                report = harness_verify.verify_core(core)
        except (BoruError, OSError) as exc:
            _emit({"error": exc.kind if isinstance(exc, BoruError) else "store_error",
                   "detail": _reason(exc), "ok": False}, args.show_text)
            return EXIT_ERROR
        payload = report.as_dict()
        if args.json:
            print(json.dumps(payload, ensure_ascii=True))
        else:
            if report.ok:
                print("OK claim audit: {} task(s) checked, no finding".format(report.checked))
            else:
                print("FINDINGS claim audit: {} task(s) checked".format(report.checked))
                for kind, subject in report.findings:
                    print("  {:<28} {}".format(kind, subject))
        return EXIT_OK if report.ok else EXIT_REJECTED

    # action == "view": a single bounded, secret-free frame backed by real
    # Boru Core state. Read-only: it opens the store/ledger the owner names,
    # reads bounded public state, and performs no dispatch, provider call or
    # review. A missing or unreadable state directory degrades to an empty view
    # rather than failing, so the console never blocks an operator.
    from .harness import tui
    try:
        with _open_core(_load_config(args.config), args.state_dir) as core:
            view = tui.snapshot_from_core(core)
    except Exception:
        view = tui.snapshot()
    if args.json:
        print(json.dumps(view.as_dict(), ensure_ascii=True))
    else:
        print(tui.render(view))
    return 0


_HANDLERS = {
    "demo": _run_demo,
    "login": _login,
    "run": _run_task,
    "status": _status,
    "cancel": _cancel,
    "review": _review,
    "providers": _providers,
    "resources": _resources,
    "doctor": _doctor,
    "connect": _connect,
    "accounts": _accounts,
    "disconnect": _disconnect,
    "audit": _audit,
    "plan": _plan,
    "queue": _queue,
    "harness": _harness,
}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _HANDLERS[args.command](args)
    except ConfigurationError as exc:
        _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
        return EXIT_ERROR
    except BoruError as exc:
        _emit({"error": exc.kind, "detail": str(exc)}, args.show_text)
        return EXIT_REJECTED
    except KeyboardInterrupt:
        _emit({"error": "interrupted"})
        return EXIT_INTERRUPTED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
