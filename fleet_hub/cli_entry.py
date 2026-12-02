"""Packaged console entrypoint for Google AI Ultra Maximizer (Fleet-Hub)."""

from __future__ import annotations

import argparse
import json
import platform
import re
import secrets as py_secrets
import socket
import subprocess
import sys
from pathlib import Path

from .approval_md import render_approval_center
from .bridges import collect_bridge_statuses, run_wakeup_trigger
from .config import (
    SECRETS_ENV_PATH,
    detect_ai_hub,
    load_secrets,
    redact_path,
    redact_text_privacy,
    save_settings_patch,
)
from .daemon import register_delivery, run_daemon, scan_once
from .db import FleetDB
from .notifier import send_test_message
from .service_manager import init_workspace, manage_service
from .telemetry import collect_cockpit_snapshot, sync_gcp_credits_live
from .updater import check_for_updates, perform_self_update
from .worktree import approve_task, create_isolated_worktree, request_revision, resolve_repo_map


def cmd_scan(_args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    res = scan_once(db, ai_hub)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    secrets = load_secrets()
    repos = resolve_repo_map(ai_hub)
    is_priv = bool(getattr(args, "privacy", False)) or secrets.fleet_privacy_mode
    raw_tasks = db.list_tasks(limit=30)
    if is_priv:
        tasks = []
        for t in raw_tasks:
            item = dict(t)
            for k in ("worktree_path", "project_repo_path", "source_file"):
                if item.get(k):
                    item[k] = redact_path(str(item[k]), privacy=True)
            for k in ("title", "diff_stat", "verify_output", "raw_markdown", "revision_note"):
                if item.get(k):
                    item[k] = redact_text_privacy(str(item[k]), privacy=True)
            tasks.append(item)
    else:
        tasks = raw_tasks
    snap = collect_cockpit_snapshot(db, ai_hub, force=True, privacy=is_priv)

    if getattr(args, "json", False):
        print(json.dumps({"repos": len(repos), "tasks": tasks, **snap}, ensure_ascii=False, indent=2))
        return 0

    print(f"AI-Projects Hub : {redact_path(str(ai_hub), privacy=is_priv)}")
    print(f"Linked Repos    : {len(repos)}")
    print(f"Triage Engine   : {'Paid Gemini API (' + secrets.gemini_triage_model + ')' if secrets.paid_api_enabled else 'Zero-Token Rules'}")
    print(f"Notifier        : {'Apprise (' + str(len(secrets.all_notify_urls())) + ' channel)' if secrets.notify_enabled else 'Not configured'}")
    cockpit_urls = [f"http://127.0.0.1:{secrets.fleet_port}"]
    if secrets.fleet_bind_host.lower() not in ("127.0.0.1", "localhost", "::1", "[::1]") and secrets.remote_access_configured:
        if is_priv:
            cockpit_urls.append(f"http://<redacted>:{secrets.fleet_port}")
        else:
            for rh in secrets.allowed_hosts_list():
                has_port = ":" in rh and not (rh.startswith("[") and rh.endswith("]"))
                cockpit_urls.append(f"http://{rh if has_port else f'{rh}:{secrets.fleet_port}'}")
    print(f"Cockpit URL     : {' · '.join(cockpit_urls)}")
    print("\n--- Native Runtime & Wheels ---")
    for b in snap["bridges"]:
        print(f"  {b['id']:15s}: {b['status']} | {b['detail']}")
    print("\n--- Burn Advisor ---")
    for a in snap["advisor"]:
        print(f"  [{a['severity']}] {a['title']}")
    routing = snap.get("routing") or {}
    if routing:
        print(f"\n--- Routing Verdict ({routing.get('mode', '-')}) ---")
        print(f"  Coding : {routing.get('recommended_coding_model')} | Triage: {routing.get('recommended_triage_model')}")
        print(f"  Note   : {routing.get('headline_zh')}")
    print("\n--- Quota Pools (Live Telemetry) ---")
    for p in snap["pools"]:
        print(f"  {p['pool']:20s}: {p['primary']} | {p['badge']} ({p['detail']})")
    print("\n--- Tasks ---")
    if not tasks:
        print("  (none)")
    for t in tasks:
        title_disp = redact_text_privacy(str(t["title"]), privacy=is_priv)
        print(f"  [{t['status']}] {t['task_id']} | {t['project']} | {title_disp} | wt={t['worktree_path'] or '-'}")
    return 0


def cmd_refresh_telemetry(_args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    snap = collect_cockpit_snapshot(db, ai_hub, force=True, bypass_probe_cooldown=True)
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    secrets = load_secrets()
    bridges = collect_bridge_statuses(secrets, force=True)
    print(json.dumps({"ai_hub": str(detect_ai_hub()), "bridges": bridges}, ensure_ascii=False, indent=2))
    return 0


def cmd_wakeup(_args: argparse.Namespace) -> int:
    ok, msg = run_wakeup_trigger()
    print(msg)
    return 0 if ok else 1


def cmd_create_worktree(args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    repos = resolve_repo_map(ai_hub)
    if args.project not in repos:
        print(f"Unknown project: {args.project}", file=sys.stderr)
        return 1
    repo_path = Path(repos[args.project]["local_path"])
    wt_path, branch, base_sha = create_isolated_worktree(repo_path, ai_hub, args.project, args.slug, args.base)
    if args.task_id and db.get_task(args.task_id):
        db.update_task_fields(
            args.task_id,
            status="RUNNING",
            worktree_path=str(wt_path),
            branch_name=branch,
            base_sha=base_sha,
        )
        db.add_event(args.task_id, "WORKTREE_CREATED", f"{branch} @ {wt_path}")
    print(json.dumps({"worktree_path": str(wt_path), "branch": branch, "base_sha": base_sha}, ensure_ascii=False))
    return 0


def cmd_register_delivery(args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    diff_stat = Path(args.diff_file).read_text(encoding="utf-8") if args.diff_file else args.diff_stat
    verify_out = Path(args.verify_file).read_text(encoding="utf-8") if args.verify_file else args.verify_output
    task = register_delivery(
        db=db,
        ai_hub=ai_hub,
        task_id=args.task_id,
        worktree_path=args.worktree,
        branch_name=args.branch,
        head_sha=args.head_sha,
        diff_stat=diff_stat,
        verify_output=verify_out,
        cost_summary=args.cost,
        title=args.title,
        project=args.project,
    )
    print(json.dumps({"ok": True, "task_id": task["task_id"], "status": task["status"]}, ensure_ascii=False))
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    secrets = load_secrets()
    ok, msg = approve_task(db, ai_hub, args.task_id)
    render_approval_center(db, ai_hub, secrets)
    print(msg)
    return 0 if ok else 1


def cmd_revise(args: argparse.Namespace) -> int:
    ai_hub = detect_ai_hub()
    db = FleetDB()
    secrets = load_secrets()
    ok, msg = request_revision(db, args.task_id, args.note)
    render_approval_center(db, ai_hub, secrets)
    print(msg)
    return 0 if ok else 1


def cmd_notify_test(_args: argparse.Namespace) -> int:
    ok, msg = send_test_message(load_secrets())
    print(msg)
    return 0 if ok else 1


def cmd_daemon(_args: argparse.Namespace) -> int:
    run_daemon()
    return 0


def cmd_init(_args: argparse.Namespace) -> int:
    for line in init_workspace():
        print(f"✓ {line}")
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    ok, msg = manage_service(args.action)
    print(msg)
    return 0 if ok else 1


def cmd_sync_gcp(_args: argparse.Namespace) -> int:
    ok, msg, parsed = sync_gcp_credits_live(FleetDB(), login_mode=False)
    print(json.dumps({"ok": ok, "message": msg, "data": parsed}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_gcp_login(_args: argparse.Namespace) -> int:
    ok, msg, _ = sync_gcp_credits_live(FleetDB(), login_mode=True)
    print(msg)
    return 0 if ok else 1


def cmd_check_update(args: argparse.Namespace) -> int:
    info = check_for_updates(FleetDB(), load_secrets(), force=True)
    if getattr(args, "json", False):
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("ok") else 1
    if not info.get("ok"):
        print(f"Update check failed: {info.get('error')}")
        return 1
    if info.get("update_available"):
        print(
            f"Update available ({info.get('channel')}): "
            f"v{info.get('local_version')} ({info.get('local_short_sha')}) -> {info.get('target_ref')}"
        )
        summary = info.get("release_summary") or info.get("commit_message") or ""
        if summary:
            print(f"Summary: {summary}")
        if not info.get("can_auto_update"):
            print(f"Auto-update blocked: {info.get('block_reason')}")
        else:
            print("Run `ultra update` to fast-forward and restart service.")
    else:
        print(f"Up to date: v{info.get('local_version')} ({info.get('local_short_sha')})")
    return 0


def _parse_darwin_ifconfig_routable_ipv4(output: str) -> list[str]:
    """Return active, non-/32 IPv4 addresses from macOS ifconfig output."""
    routable: list[str] = []
    cur_active = False
    cur_ips: list[str] = []

    def _flush() -> None:
        if cur_active:
            for ip in cur_ips:
                if not ip.startswith(("127.", "169.254.", "0.")) and ip not in routable:
                    routable.append(ip)

    for raw_line in (output or "").splitlines():
        if raw_line and not raw_line[0].isspace() and ":" in raw_line:
            _flush()
            cur_active = False
            cur_ips = []
            continue
        stripped = raw_line.strip()
        if stripped == "status: active":
            cur_active = True
            continue
        m = re.match(r"^inet\s+(\d+\.\d+\.\d+\.\d+)\s+netmask\s+(\S+)", stripped)
        if m:
            ip, mask = m.group(1), m.group(2).lower()
            if mask not in ("0xffffffff", "255.255.255.255"):
                cur_ips.append(ip)
    _flush()
    return routable


def _detect_lan_hosts() -> list[str]:
    """Discover non-loopback routable local IPv4 addresses and mDNS/hostname for remote allowlist."""
    hosts: list[str] = []

    def _add(val: str) -> None:
        item = val.strip().lower()
        if not item or item.startswith(("127.", "169.254.", "0.", "198.18.", "198.19.")):
            return
        if item not in hosts:
            hosts.append(item)

    # Probe default-route interface first so the primary active LAN IP comes #1.
    for probe_target in (("1.1.1.1", 80), ("10.255.255.255", 1)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(probe_target)
            _add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()

    sys_name = platform.system()
    if sys_name == "Darwin":
        try:
            proc = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                for ip in _parse_darwin_ifconfig_routable_ipv4(proc.stdout):
                    _add(ip)
        except (subprocess.SubprocessError, OSError):
            pass
    else:
        try:
            proc = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                for tok in proc.stdout.split():
                    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", tok):
                        _add(tok)
        except (subprocess.SubprocessError, OSError):
            pass

    if sys_name == "Darwin":
        try:
            proc = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=3)
            local_name = proc.stdout.strip()
            if proc.returncode == 0 and local_name:
                _add(f"{local_name}.local")
        except (subprocess.SubprocessError, OSError):
            pass

    raw_host = socket.gethostname().strip()
    if raw_host and "." in raw_host and not raw_host.lower().endswith(".localhost"):
        _add(raw_host)
    elif raw_host and not raw_host.lower().endswith(".local"):
        _add(f"{raw_host}.local")

    return hosts


def _clean_allow_host_entries(raw_items: list[str]) -> list[str]:
    cleaned: list[str] = []
    for chunk in raw_items:
        for raw in re.split(r"[,;\n]+", chunk or ""):
            item = raw.strip().lower()
            for prefix in ("https://", "http://"):
                if item.startswith(prefix):
                    item = item[len(prefix) :]
                    break
            item = item.rstrip("/")
            if not item or item == "*" or any(ch.isspace() for ch in item) or "/" in item:
                continue
            if item not in cleaned:
                cleaned.append(item)
    return cleaned


def _format_cockpit_urls(hosts: list[str], port: int) -> list[str]:
    urls = [f"http://127.0.0.1:{port}"]
    for h in hosts:
        has_port = ":" in h and not (h.startswith("[") and h.endswith("]"))
        urls.append(f"http://{h if has_port else f'{h}:{port}'}")
    return urls


def cmd_remote(args: argparse.Namespace) -> int:
    action = args.remote_action
    secrets = load_secrets()

    if action == "status":
        enabled = secrets.fleet_bind_host.lower() not in ("127.0.0.1", "localhost", "::1", "[::1]") and secrets.remote_access_configured
        hosts = secrets.allowed_hosts_list()
        print(f"Remote Access   : {'ENABLED' if enabled else 'DISABLED (loopback only)'}")
        print(f"Bind Host       : {secrets.fleet_bind_host}:{secrets.fleet_port}")
        print(f"Allowed Hosts   : {', '.join(hosts) if hosts else '(loopback only)'}")
        print(f"Trust Proxy     : {'1' if secrets.fleet_trust_proxy else '0'}")
        if secrets.fleet_access_token:
            tok_disp = secrets.fleet_access_token if getattr(args, "show_token", False) else f"<configured, {len(secrets.fleet_access_token)} chars>"
        else:
            tok_disp = "<unset>"
        print(f"Access Token    : {tok_disp}")
        print(f"Secrets Path    : {SECRETS_ENV_PATH}")
        if enabled:
            print("URLs            :")
            for u in _format_cockpit_urls(hosts, secrets.fleet_port):
                print(f"  - {u}")
        return 0

    if action == "enable":
        bind_host = (args.bind_host or "0.0.0.0").strip()
        if any(ch.isspace() or ch in ("\r", "\n", "\x00") for ch in bind_host):
            print("Invalid bind host", file=sys.stderr)
            return 1
        merged_hosts: list[str] = []
        base_hosts = [] if getattr(args, "replace_hosts", False) else secrets.allowed_hosts_list()
        for h in [*_detect_lan_hosts(), *base_hosts, *_clean_allow_host_entries(args.allow_host or [])]:
            if h not in merged_hosts:
                merged_hosts.append(h)

        generated = False
        token = secrets.fleet_access_token
        if len(token) < 16:
            token = py_secrets.token_urlsafe(24)
            generated = True

        trust_proxy = "1" if (getattr(args, "trust_proxy", False) or secrets.fleet_trust_proxy) else "0"
        save_settings_patch(
            {
                "FLEET_BIND_HOST": bind_host,
                "FLEET_ALLOWED_HOSTS": ",".join(merged_hosts),
                "FLEET_ACCESS_TOKEN": token,
                "FLEET_TRUST_PROXY": trust_proxy,
            }
        )
        if not getattr(args, "no_restart", False):
            ok, msg = manage_service("install")
            print(msg)
            if not ok:
                return 1
        print(f"Remote access enabled on {bind_host}:{secrets.fleet_port}")
        print(f"Secrets saved in: {SECRETS_ENV_PATH} (chmod 600)")
        if generated:
            print(f"Generated Access Token: {token}")
        else:
            print("Access Token: kept existing token (run `ultra remote status --show-token` to view)")
        print("Accessible URLs:")
        for u in _format_cockpit_urls(merged_hosts, secrets.fleet_port):
            print(f"  - {u}")
        return 0

    if action == "rotate-token":
        new_token = py_secrets.token_urlsafe(24)
        save_settings_patch({"FLEET_ACCESS_TOKEN": new_token})
        db = FleetDB()
        db.bump_session_epoch()
        db.rotate_csrf_token()
        print(f"Rotated Access Token (saved to {SECRETS_ENV_PATH}): {new_token}")
        print("Previous browser sessions are now invalid.")
        return 0

    # disable
    save_settings_patch(
        {
            "FLEET_BIND_HOST": "127.0.0.1",
            "FLEET_ALLOWED_HOSTS": "",
            "FLEET_ACCESS_TOKEN": "",
            "FLEET_TRUST_PROXY": "0",
        }
    )
    if not getattr(args, "no_restart", False):
        if manage_service("status")[0]:
            ok, msg = manage_service("install")
            print(msg)
            if not ok:
                return 1
        else:
            print(
                "Note: no managed background service is active; if you started a foreground `ultra daemon`, stop and restart it to unbind 0.0.0.0.",
                file=sys.stderr,
            )
    print("Remote access disabled; cockpit reverted to loopback 127.0.0.1 only.")
    return 0


def cmd_update(_args: argparse.Namespace) -> int:
    ok, msg, meta = perform_self_update(FleetDB(), load_secrets(), schedule_restart=False)
    print(msg)
    if ok and meta.get("updated"):
        if manage_service("status")[0]:
            r_ok, r_msg = manage_service("restart")
            print(r_msg)
            return 0 if r_ok else 1
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="ultra", description="Google AI Ultra Maximizer (Fleet-Hub v3.0)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Scan AI-Projects once")
    p_scan.add_argument("--once", action="store_true", help="Run a single scan")
    p_scan.set_defaults(func=cmd_scan)

    p_status = sub.add_parser("status", help="Show pools, burn advisor, native runtime, and tasks")
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_status.add_argument("--privacy", action="store_true", help="Mask emails and home paths")
    p_status.set_defaults(func=cmd_status)

    p_doc = sub.add_parser("doctor", help="Check native Antigravity and wheels (agy-lens, agent-desktop, apprise)")
    p_doc.set_defaults(func=cmd_doctor)

    p_wake = sub.add_parser("wakeup", help="Warm up Antigravity 5h rolling quota window")
    p_wake.set_defaults(func=cmd_wakeup)

    p_wt = sub.add_parser("create-worktree", help="Create isolated worktree for a project")
    p_wt.add_argument("--project", required=True)
    p_wt.add_argument("--slug", required=True)
    p_wt.add_argument("--base", default="HEAD")
    p_wt.add_argument("--task-id", default="")
    p_wt.set_defaults(func=cmd_create_worktree)

    p_reg = sub.add_parser("register-delivery", help="Register worktree build for Yellow-Zone approval")
    p_reg.add_argument("--task-id", required=True)
    p_reg.add_argument("--worktree", required=True)
    p_reg.add_argument("--branch", required=True)
    p_reg.add_argument("--head-sha", required=True)
    p_reg.add_argument("--diff-stat", default="")
    p_reg.add_argument("--diff-file", default="")
    p_reg.add_argument("--verify-output", default="")
    p_reg.add_argument("--verify-file", default="")
    p_reg.add_argument("--cost", default="0-Token / local check")
    p_reg.add_argument("--title", default="")
    p_reg.add_argument("--project", default="")
    p_reg.set_defaults(func=cmd_register_delivery)

    p_app = sub.add_parser("approve", help="Approve and merge a task")
    p_app.add_argument("task_id")
    p_app.set_defaults(func=cmd_approve)

    p_rev = sub.add_parser("revise", help="Request revision on a task")
    p_rev.add_argument("task_id")
    p_rev.add_argument("note")
    p_rev.set_defaults(func=cmd_revise)

    p_nt = sub.add_parser("notify-test", help="Send an Apprise / Telegram test message")
    p_nt.set_defaults(func=cmd_notify_test)

    p_rt = sub.add_parser("refresh-telemetry", help="Refresh live probes (Antigravity, Colab, Flow, Drive, Wheels)")
    p_rt.set_defaults(func=cmd_refresh_telemetry)

    p_d = sub.add_parser("daemon", help="Run watcher daemon and cockpit HTTP server")
    p_d.set_defaults(func=cmd_daemon)

    p_init = sub.add_parser("init", help="Initialize secrets.env, workspace directories, and registry")
    p_init.set_defaults(func=cmd_init)

    p_svc = sub.add_parser("service", help="Manage background service (launchd / systemd)")
    p_svc.add_argument("action", choices=["install", "status", "restart", "uninstall"])
    p_svc.set_defaults(func=cmd_service)

    p_gcp = sub.add_parser("sync-gcp-credits", help="Headlessly read active GCP Billing Credits table (incl. Cloud/API deductions)")
    p_gcp.set_defaults(func=cmd_sync_gcp)

    p_gcpl = sub.add_parser("gcp-login", help="Open one-time browser login for Google Cloud Billing Credits probe")
    p_gcpl.set_defaults(func=cmd_gcp_login)

    p_chk = sub.add_parser("check-update", help="Check GitHub Releases & main branch for newer versions")
    p_chk.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_chk.set_defaults(func=cmd_check_update)

    p_upd = sub.add_parser("update", help="Fast-forward local repository from GitHub and restart background service")
    p_upd.set_defaults(func=cmd_update)

    p_rem = sub.add_parser("remote", help="Configure fail-closed remote cockpit access & token auth")
    rem_sub = p_rem.add_subparsers(dest="remote_action", required=True)

    p_rem_st = rem_sub.add_parser("status", help="Show remote access configuration and active URLs")
    p_rem_st.add_argument("--show-token", action="store_true", help="Print the configured FLEET_ACCESS_TOKEN")
    p_rem_st.set_defaults(func=cmd_remote)

    p_rem_en = rem_sub.add_parser("enable", help="Bind non-loopback interface with token auth & Host allowlist")
    p_rem_en.add_argument("--bind-host", default="0.0.0.0", help="Listen IP (default: 0.0.0.0)")
    p_rem_en.add_argument("--allow-host", action="append", default=[], help="Extra allowed Host/domain (repeatable or comma-separated)")
    p_rem_en.add_argument("--replace-hosts", action="store_true", help="Replace previously stored allowlist hosts instead of merging")
    p_rem_en.add_argument("--trust-proxy", action="store_true", help="Trust X-Forwarded-Proto/For from loopback reverse proxy")
    p_rem_en.add_argument("--no-restart", action="store_true", help="Update config without installing/restarting service")
    p_rem_en.set_defaults(func=cmd_remote)

    p_rem_rot = rem_sub.add_parser("rotate-token", help="Generate a new FLEET_ACCESS_TOKEN (invalidates old cookies)")
    p_rem_rot.set_defaults(func=cmd_remote)

    p_rem_dis = rem_sub.add_parser("disable", help="Disable remote access and revert to 127.0.0.1 loopback only")
    p_rem_dis.add_argument("--no-restart", action="store_true", help="Update config without restarting service")
    p_rem_dis.set_defaults(func=cmd_remote)

    args = parser.parse_args()
    return args.func(args)
