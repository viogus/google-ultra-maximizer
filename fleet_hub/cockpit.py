"""Localhost-only Web Cockpit HTTP server (approvals, live telemetry, calibration settings)."""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import json
import math
import re
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .approval_md import render_approval_center
from .bridges import GITHUB_REPO_URL, check_github_starred, run_wakeup_trigger, star_github_repo
from .cockpit_ui import render_cockpit_page, render_login_page
from .config import (
    RuntimeSecrets,
    has_disallowed_control_chars,
    is_valid_proxy_url,
    load_secrets,
    redact_path,
    redact_text_privacy,
    save_settings_patch,
)
from .db import FleetDB
from .notifier import _ALLOWED_NOTIFY_SCHEMES, _TG_CHAT_RE, _TG_TOKEN_RE, send_test_message
from .telemetry import collect_cockpit_snapshot, invalidate_telemetry_cache, sync_gcp_credits_live
from .updater import check_for_updates, perform_self_update
from .worktree import approve_task, request_revision, resolve_repo_map

NUMERIC_SETTINGS = (
    "PAID_API_MONTHLY_USD",
    "PAID_API_EXTERNAL_USED_USD",
    "FLOW_MONTHLY_CREDITS",
    "COLAB_MONTHLY_CU",
)
TEXT_SETTINGS = (
    "GEMINI_TRIAGE_MODEL",
    "FLEET_PROXY",
)
SECRET_SETTINGS = (
    "FLEET_NOTIFY_URLS",
    "GEMINI_PAID_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)
MAX_BODY_BYTES = 65536
SESSION_COOKIE_NAME = "fleet_session"
SESSION_TTL_SEC = 7 * 86400
LOGIN_WINDOW_SEC = 300.0
LOGIN_MAX_FAILURES = 10
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    max_concurrent_requests = 64

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[BaseHTTPRequestHandler]) -> None:
        self._req_sem = threading.BoundedSemaphore(self.max_concurrent_requests)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._req_sem.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._req_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._req_sem.release()


class _ReusableThreadingHTTPServerV6(_ReusableThreadingHTTPServer):
    address_family = socket.AF_INET6


def _strip_default_port(netloc: str, scheme: str) -> str:
    val = (netloc or "").strip().lower()
    if scheme == "http" and val.endswith(":80"):
        return val[:-3]
    if scheme == "https" and val.endswith(":443"):
        return val[:-4]
    return val


def _safe_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _sign_session_cookie(token: str, exp_ts: int, epoch: int = 1) -> str:
    sig = hmac.new(
        token.encode("utf-8"),
        f"fleet-session:{epoch}:{exp_ts}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{epoch}.{exp_ts}.{sig}"


def _verify_session_cookie(
    cookie_val: str,
    token: str,
    now_ts: float | None = None,
    expected_epoch: int = 1,
) -> bool:
    if not token or not cookie_val or cookie_val.count(".") != 2:
        return False
    epoch_str, exp_str, sig = cookie_val.split(".", 2)
    if (
        not epoch_str.isascii()
        or not epoch_str.isdigit()
        or len(epoch_str) > 10
        or not exp_str.isascii()
        or not exp_str.isdigit()
        or len(exp_str) > 12
        or not sig
    ):
        return False
    epoch = int(epoch_str)
    exp_ts = int(exp_str)
    if epoch != expected_epoch:
        return False
    cur_ts = time.time() if now_ts is None else now_ts
    if exp_ts <= cur_ts or exp_ts > cur_ts + SESSION_TTL_SEC + 86400:
        return False
    expected = _sign_session_cookie(token, exp_ts, epoch=epoch)
    return _safe_compare(f"{epoch}.{exp_ts}.{sig}", expected)


def _extract_cookie(cookie_header: str, name: str) -> str:
    if not cookie_header:
        return ""
    try:
        jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
        jar.load(cookie_header)
        if name in jar:
            return jar[name].value
    except http.cookies.CookieError:
        pass
    for part in cookie_header.split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k.strip() == name:
            return v.strip().strip('"')
    return ""
_HTML_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


def _redact_state_payload(
    tasks: list[dict[str, Any]],
    repos: list[dict[str, str]],
    events: list[dict[str, Any]],
    privacy: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]]]:
    if not privacy:
        return tasks, repos, events
    red_tasks = []
    for t in tasks:
        item = dict(t)
        for k in ("worktree_path", "project_repo_path", "source_file"):
            if item.get(k):
                item[k] = redact_path(str(item[k]), privacy=True)
        for k in ("title", "diff_stat", "verify_output", "raw_markdown", "revision_note"):
            if item.get(k):
                item[k] = redact_text_privacy(str(item[k]), privacy=True)
        red_tasks.append(item)
    red_repos = [
        {
            **r,
            "local_path": redact_path(str(r.get("local_path") or ""), privacy=True),
            "cloud_path": redact_path(str(r.get("cloud_path") or ""), privacy=True),
        }
        for r in repos
    ]
    red_events = [
        {**ev, "detail": redact_text_privacy(str(ev.get("detail") or ""), privacy=True)}
        for ev in events
    ]
    return red_tasks, red_repos, red_events


class CockpitServer:
    """Thread-safe wrapper around ThreadingHTTPServer (loopback by default, fail-closed remote auth)."""

    def __init__(self, db: FleetDB, ai_hub: Path, port: int = 7788, bind_host: str | None = None) -> None:
        self.db = db
        self.ai_hub = ai_hub
        self.port = port
        self.csrf_token = self.db.get_or_create_csrf_token()
        self._serving = False
        self._login_lock = threading.Lock()
        self._login_failures: dict[str, list[float]] = {}

        runtime = load_secrets()
        requested_host = (bind_host if bind_host is not None else runtime.fleet_bind_host).strip() or "127.0.0.1"
        if requested_host.lower() not in _LOOPBACK_HOSTS and not runtime.remote_access_configured:
            self.db.add_event(
                "cockpit",
                "REMOTE_BIND_REFUSED",
                f"Refused non-loopback bind '{requested_host}' without FLEET_ACCESS_TOKEN (>=16 chars); falling back to 127.0.0.1",
            )
            requested_host = "127.0.0.1"
        self.bind_host = requested_host
        self._non_loopback_bound = self.bind_host.lower() not in _LOOPBACK_HOSTS
        bind_addr = self.bind_host[1:-1] if (self.bind_host.startswith("[") and self.bind_host.endswith("]")) else self.bind_host
        srv_cls = _ReusableThreadingHTTPServerV6 if ":" in bind_addr else _ReusableThreadingHTTPServer
        self.server = srv_cls((bind_addr, port), self._make_handler())

    def _is_login_rate_limited(self, client_ip: str) -> bool:
        cutoff = time.monotonic() - LOGIN_WINDOW_SEC
        with self._login_lock:
            recent = [ts for ts in self._login_failures.get(client_ip, []) if ts >= cutoff]
            if recent:
                self._login_failures[client_ip] = recent
            else:
                self._login_failures.pop(client_ip, None)
            return len(recent) >= LOGIN_MAX_FAILURES

    def _record_login_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        cutoff = now - LOGIN_WINDOW_SEC
        with self._login_lock:
            for ip in list(self._login_failures):
                kept = [ts for ts in self._login_failures[ip] if ts >= cutoff]
                if kept:
                    self._login_failures[ip] = kept
                else:
                    del self._login_failures[ip]
            recent = self._login_failures.get(client_ip, [])
            recent.append(now)
            self._login_failures[client_ip] = recent
            if len(self._login_failures) > 2048:
                oldest_ip = min(self._login_failures, key=lambda k: self._login_failures[k][-1])
                self._login_failures.pop(oldest_ip, None)

    def _clear_login_failures(self, client_ip: str) -> None:
        with self._login_lock:
            self._login_failures.pop(client_ip, None)

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self.server.serve_forever()
        finally:
            self._serving = False

    def shutdown(self) -> None:
        if self._serving:
            self.server.shutdown()
        self.server.server_close()

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        cockpit = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 15

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_security_headers(self, *, is_html: bool = False) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header("Cache-Control", "no-store")
                if is_html:
                    self.send_header("Content-Security-Policy", _HTML_CSP)

            def _log_reject(self, reason: str, path: str) -> None:
                peer = str(self.client_address[0])[:64] if self.client_address else "-"
                host = (self.headers.get("Host") or "-").strip()[:120]
                origin = (self.headers.get("Origin") or "-").strip()[:120]
                sec_fetch = (self.headers.get("Sec-Fetch-Site") or "-").strip()[:64]
                clean_path = (urllib.parse.urlsplit(path).path or "/")[:120]
                try:
                    sys.stderr.write(
                        f"[cockpit] reject={reason} path={clean_path!r} peer={peer} "
                        f"host={host!r} origin={origin!r} sec_fetch={sec_fetch!r}\n"
                    )
                    sys.stderr.flush()
                except OSError:
                    pass

            def _send_bytes(
                self,
                code: int,
                content_type: str,
                body: bytes,
                *,
                is_html: bool = False,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for hk, hv in extra_headers or ():
                    self.send_header(hk, hv)
                self._send_security_headers(is_html=is_html)
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _send_json(
                self,
                code: int,
                data: dict[str, Any],
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self._send_bytes(code, "application/json; charset=utf-8", body, extra_headers=extra_headers)

            def _send_html(
                self,
                code: int,
                content: str,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                self._send_bytes(
                    code,
                    "text/html; charset=utf-8",
                    content.encode("utf-8"),
                    is_html=True,
                    extra_headers=extra_headers,
                )

            def _redirect(
                self,
                location: str,
                code: int = 303,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                safe_loc = "/" if ("\r" in location or "\n" in location) else location
                self.send_response(code)
                self.send_header("Location", safe_loc)
                self.send_header("Content-Length", "0")
                for hk, hv in extra_headers or ():
                    self.send_header(hk, hv)
                self._send_security_headers()
                try:
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _bound_port(self) -> int:
                return int(cockpit.server.server_address[1])

            def _is_https_request(self, runtime: RuntimeSecrets) -> bool:
                if not runtime.fleet_trust_proxy:
                    return False
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    return False
                raw_proto = ", ".join(self.headers.get_all("X-Forwarded-Proto") or ())
                parts = [p.strip().lower() for p in raw_proto.split(",") if p.strip()]
                return bool(parts and parts[-1] == "https")

            def _allowed_host_set(self, runtime: RuntimeSecrets) -> set[str]:
                port = self._bound_port()
                allowed = {
                    "127.0.0.1",
                    "localhost",
                    "::1",
                    "[::1]",
                    f"127.0.0.1:{port}",
                    f"localhost:{port}",
                    f"[::1]:{port}",
                }
                if runtime.remote_access_configured:
                    for h in runtime.allowed_hosts_list():
                        allowed.add(h)
                        if ":" not in h or (h.startswith("[") and h.endswith("]")):
                            allowed.add(f"{h}:{port}")
                return allowed

            def _is_allowed_host(self, runtime: RuntimeSecrets) -> bool:
                host_vals = self.headers.get_all("Host") or []
                if len(host_vals) > 1:
                    return False
                host = (host_vals[0] if host_vals else "").strip().lower()
                if not host:
                    return (not cockpit._non_loopback_bound) and (not runtime.fleet_access_token)
                if cockpit._non_loopback_bound and not runtime.remote_access_configured:
                    return False
                allowed = self._allowed_host_set(runtime)
                if host in allowed:
                    return True
                if _strip_default_port(host, "http") in allowed:
                    return True
                if runtime.fleet_trust_proxy and _strip_default_port(host, "https") in allowed:
                    return True
                return False

            def _is_same_origin(self, runtime: RuntimeSecrets) -> bool:
                sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sec_fetch in ("cross-site", "same-site"):
                    return False
                origin = (self.headers.get("Origin") or "").strip().lower()
                if not origin:
                    return True
                if origin == "null":
                    return sec_fetch == "same-origin"
                parsed_org = urllib.parse.urlsplit(origin)
                if parsed_org.scheme not in ("http", "https") or parsed_org.path or parsed_org.query or parsed_org.fragment:
                    return False
                allowed = self._allowed_host_set(runtime)
                netloc = parsed_org.netloc.lower()
                norm_org = _strip_default_port(netloc, parsed_org.scheme)
                if netloc not in allowed and norm_org not in allowed:
                    return False
                host = (self.headers.get("Host") or "").strip().lower()
                if host and netloc != host and norm_org != _strip_default_port(host, parsed_org.scheme):
                    return False
                return True

            def _check_auth(self, runtime: RuntimeSecrets) -> tuple[bool, bool]:
                """Return (authenticated, rate_limited) sharing per-IP throttle across Bearer & /login."""
                if cockpit._non_loopback_bound and not runtime.remote_access_configured:
                    return False, False
                if not runtime.fleet_access_token:
                    return True, False
                auth = (self.headers.get("Authorization") or "").strip()
                if auth[:7].lower() == "bearer ":
                    client_ip = self._client_ip(runtime)
                    if cockpit._is_login_rate_limited(client_ip):
                        self._log_reject("too_many_attempts", self.path)
                        return False, True
                    supplied = auth[7:].strip()
                    if supplied and _safe_compare(supplied, runtime.fleet_access_token):
                        cockpit._clear_login_failures(client_ip)
                        return True, False
                    cockpit._record_login_failure(client_ip)
                    self._log_reject("invalid_bearer", self.path)
                    return False, False
                cookie_val = _extract_cookie(self.headers.get("Cookie") or "", SESSION_COOKIE_NAME)
                if cookie_val and _verify_session_cookie(
                    cookie_val,
                    runtime.fleet_access_token,
                    expected_epoch=cockpit.db.get_session_epoch(),
                ):
                    return True, False
                return False, False

            def _is_authenticated(self, runtime: RuntimeSecrets) -> bool:
                ok, _ = self._check_auth(runtime)
                return ok

            def _client_ip(self, runtime: RuntimeSecrets) -> str:
                peer = str(self.client_address[0])
                if runtime.fleet_trust_proxy and peer in ("127.0.0.1", "::1"):
                    xff = ", ".join(self.headers.get_all("X-Forwarded-For") or ()).strip()
                    if xff:
                        for entry in reversed(xff.split(",")):
                            cand = entry.strip()
                            if cand and cand not in ("127.0.0.1", "::1"):
                                return cand
                return peer

            def _read_body(self) -> str:
                te_vals = self.headers.get_all("Transfer-Encoding") or []
                cl_vals = self.headers.get_all("Content-Length") or []
                if te_vals and cl_vals:
                    raise ValueError("conflicting_framing")
                if len(cl_vals) > 1:
                    raise ValueError("duplicate_content_length")
                deadline = time.monotonic() + 15.0
                if any("chunked" in v.lower() for v in te_vals):
                    chunks: list[bytes] = []
                    total = 0
                    empty_lines = 0
                    chunk_count = 0
                    while True:
                        if time.monotonic() > deadline:
                            raise ValueError("body_timeout")
                        raw_line = self.rfile.readline(1024)
                        if not raw_line:
                            break
                        line = raw_line.strip()
                        if not line:
                            empty_lines += 1
                            if empty_lines > 8:
                                raise ValueError("too_many_empty_lines")
                            continue
                        chunk_count += 1
                        if chunk_count > 256:
                            raise ValueError("too_many_chunks")
                        size = int(line.split(b";", 1)[0], 16)
                        if size < 0:
                            raise ValueError("negative_chunk_size")
                        if size == 0:
                            self.rfile.readline(1024)
                            break
                        if total + size > MAX_BODY_BYTES:
                            raise ValueError("payload_too_large")
                        chunk = self.rfile.read(size)
                        if len(chunk) < size:
                            raise ValueError("truncated_chunk")
                        chunks.append(chunk)
                        total += size
                        self.rfile.readline(1024)
                    return b"".join(chunks).decode("utf-8", errors="replace")
                raw_len = (cl_vals[0] if cl_vals else "0").strip()
                if not raw_len.isascii() or not raw_len.isdigit() or len(raw_len) > 10:
                    raise ValueError("invalid_content_length")
                length = int(raw_len)
                if length < 0 or length > MAX_BODY_BYTES:
                    raise ValueError("invalid_content_length")
                return self.rfile.read(length).decode("utf-8", errors="replace")

            def do_GET(self) -> None:
                runtime = load_secrets()
                if not self._is_allowed_host(runtime):
                    self._log_reject("forbidden_host", self.path)
                    self._send_json(403, {"ok": False, "error": "forbidden_host"})
                    return
                if not self.path.startswith("/") or self.path.startswith("//"):
                    self._send_json(400, {"ok": False, "error": "invalid_path"})
                    return
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self._send_security_headers()
                    try:
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                privacy_q = qs.get("privacy", [""])[0]
                privacy = True if privacy_q == "1" else (False if privacy_q == "0" else None)
                lang_q = qs.get("lang", [""])[0].lower()
                lang = lang_q if lang_q in ("zh", "en") else None

                if parsed.path == "/api/health":
                    auth_ok, _ = self._check_auth(runtime)
                    if (runtime.fleet_access_token or cockpit._non_loopback_bound) and not auth_ok:
                        self._send_json(200, {"ok": True, "auth_required": True})
                        return
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "port": cockpit.port,
                            "bind_host": cockpit.bind_host,
                            "auth_required": bool(runtime.fleet_access_token),
                            "paid_api_enabled": runtime.paid_api_enabled,
                            "telegram_enabled": runtime.telegram_enabled,
                            "notify_enabled": runtime.notify_enabled,
                            "awaiting_count": len(cockpit.db.list_tasks(status="AWAITING_APPROVAL")),
                        },
                    )
                    return

                if parsed.path == "/login":
                    if (not runtime.fleet_access_token and not cockpit._non_loopback_bound) or self._is_authenticated(runtime):
                        self._redirect("/", code=302)
                        return
                    self._send_html(200, render_login_page(lang=lang or runtime.ui_lang))
                    return

                auth_ok, rate_limited = self._check_auth(runtime)
                if not auth_ok:
                    if rate_limited:
                        self._send_json(429, {"ok": False, "error": "too_many_attempts"})
                    elif parsed.path == "/":
                        self._redirect("/login", code=302)
                    else:
                        self._send_json(
                            401,
                            {"ok": False, "error": "unauthorized"},
                            extra_headers=[("WWW-Authenticate", "Bearer")],
                        )
                    return

                if parsed.path in (
                    "/api/approve",
                    "/api/revise",
                    "/api/refresh-telemetry",
                    "/api/settings",
                    "/api/notify-test",
                    "/api/sync-gcp-credits",
                    "/api/wakeup",
                    "/api/self-update",
                    "/api/github-star-dismiss",
                    "/logout",
                ):
                    self._redirect("/", code=302)
                    return

                if parsed.path == "/api/state":
                    use_privacy = runtime.fleet_privacy_mode if privacy is None else privacy
                    snap = collect_cockpit_snapshot(cockpit.db, cockpit.ai_hub, privacy=use_privacy)
                    tasks, repos, events = _redact_state_payload(
                        cockpit.db.list_tasks(limit=50),
                        list(resolve_repo_map(cockpit.ai_hub).values()),
                        cockpit.db.recent_events(20),
                        privacy=use_privacy,
                    )
                    self._send_json(
                        200,
                        {
                            "tasks": tasks,
                            "awaiting_count": len(cockpit.db.list_tasks(status="AWAITING_APPROVAL", limit=20)),
                            "pools": snap["pools"],
                            "advisor": snap["advisor"],
                            "routing": snap.get("routing"),
                            "bridges": snap["bridges"],
                            "lens": snap["lens"],
                            "capabilities": snap.get("capabilities"),
                            "refreshed_at": snap.get("refreshed_at") or "",
                            "repos": repos,
                            "events": events,
                        },
                    )
                    return

                if parsed.path == "/api/update-status":
                    force_upd = qs.get("force", [""])[0] == "1"
                    info = check_for_updates(cockpit.db, load_secrets(), force=force_upd)
                    self._send_json(200, info)
                    return

                if parsed.path == "/api/github-star":
                    info = check_github_starred(load_secrets())
                    maturity = cockpit.db.get_usage_maturity()
                    if info.get("starred") is None and maturity["starred_recorded"]:
                        info["starred"] = True
                    info["maturity"] = maturity
                    self._send_json(200, info)
                    return

                if parsed.path == "/":
                    msg = qs.get("msg", [""])[0]
                    ok_flag = qs.get("ok", [""])[0]
                    self._send_html(200, cockpit.render_html(msg=msg, ok_flag=ok_flag, privacy=privacy, lang=lang))
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                runtime = load_secrets()
                ctype = self.headers.get("Content-Type", "")
                is_json = "application/json" in ctype.lower()

                if not self._is_allowed_host(runtime):
                    self._log_reject("forbidden_host", self.path)
                    self._send_json(403, {"ok": False, "error": "forbidden_host"})
                    return

                if not self.path.startswith("/") or self.path.startswith("//"):
                    self._send_json(400, {"ok": False, "error": "invalid_path"})
                    return
                parsed = urllib.parse.urlsplit(self.path)

                if not self._is_same_origin(runtime):
                    self._log_reject("forbidden_origin", parsed.path)
                    if is_json:
                        self._send_json(403, {"ok": False, "error": "forbidden_origin"})
                    elif parsed.path == "/login" or not self._is_authenticated(runtime):
                        msg_403 = (
                            "非法请求来源，请刷新页面后重试"
                            if runtime.ui_lang == "zh"
                            else "Forbidden request origin; refresh and retry"
                        )
                        self._send_html(403, render_login_page(lang=runtime.ui_lang, error_msg=msg_403))
                    else:
                        self._redirect("/?ok=0&msg=" + urllib.parse.quote("非法请求来源"))
                    return

                try:
                    raw_body = self._read_body()
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_body"})
                    return

                if is_json:
                    try:
                        parsed_json = json.loads(raw_body)
                    except json.JSONDecodeError:
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return
                    if not isinstance(parsed_json, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return
                    form = parsed_json
                else:
                    parsed_qs = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
                    form = {k: v[0] for k, v in parsed_qs.items()}

                if parsed.path == "/login":
                    if cockpit._non_loopback_bound and not runtime.remote_access_configured:
                        self._send_json(403, {"ok": False, "error": "remote_token_unconfigured"})
                        return
                    if not runtime.fleet_access_token:
                        if is_json:
                            self._send_json(200, {"ok": True})
                        else:
                            self._redirect("/", code=303)
                        return
                    client_ip = self._client_ip(runtime)
                    if cockpit._is_login_rate_limited(client_ip):
                        self._log_reject("too_many_attempts", parsed.path)
                        if is_json:
                            self._send_json(429, {"ok": False, "error": "too_many_attempts"})
                        else:
                            msg_429 = "尝试次数过多，请 5 分钟后再试" if runtime.ui_lang == "zh" else "Too many attempts. Try again in 5 minutes."
                            self._send_html(429, render_login_page(lang=runtime.ui_lang, error_msg=msg_429))
                        return
                    supplied_token = str(form.get("token") or "").strip()
                    if not supplied_token or not _safe_compare(supplied_token, runtime.fleet_access_token):
                        cockpit._record_login_failure(client_ip)
                        self._log_reject("invalid_token", parsed.path)
                        if is_json:
                            self._send_json(401, {"ok": False, "error": "invalid_token"})
                        else:
                            msg_401 = "访问令牌错误" if runtime.ui_lang == "zh" else "Invalid access token"
                            self._send_html(401, render_login_page(lang=runtime.ui_lang, error_msg=msg_401))
                        return
                    cockpit._clear_login_failures(client_ip)
                    exp_ts = int(time.time()) + SESSION_TTL_SEC
                    cookie_val = _sign_session_cookie(
                        runtime.fleet_access_token,
                        exp_ts,
                        epoch=cockpit.db.get_session_epoch(),
                    )
                    secure_attr = "; Secure" if self._is_https_request(runtime) else ""
                    cookie_str = (
                        f"{SESSION_COOKIE_NAME}={cookie_val}; HttpOnly; SameSite=Lax; Path=/; "
                        f"Max-Age={SESSION_TTL_SEC}{secure_attr}"
                    )
                    if is_json:
                        self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_str)])
                    else:
                        self._redirect("/", code=303, extra_headers=[("Set-Cookie", cookie_str)])
                    return

                auth_ok, rate_limited = self._check_auth(runtime)
                if not auth_ok:
                    if rate_limited:
                        self._send_json(429, {"ok": False, "error": "too_many_attempts"})
                    elif is_json:
                        self._send_json(
                            401,
                            {"ok": False, "error": "unauthorized"},
                            extra_headers=[("WWW-Authenticate", "Bearer")],
                        )
                    else:
                        self._redirect("/login", code=303)
                    return

                def _home_redirect_url(ok_val: str, msg_val: str) -> str:
                    params: list[tuple[str, str]] = [("ok", ok_val), ("msg", msg_val)]
                    lang_val = str(form.get("lang") or "").strip().lower()
                    priv_val = str(form.get("privacy") or "").strip()
                    if not lang_val or not priv_val:
                        ref = self.headers.get("Referer", "")
                        if ref:
                            ref_qs = urllib.parse.parse_qs(urllib.parse.urlparse(ref).query)
                            if not lang_val and ref_qs.get("lang", [""])[0].lower() in ("zh", "en"):
                                lang_val = ref_qs["lang"][0].lower()
                            if not priv_val and ref_qs.get("privacy", [""])[0] in ("0", "1"):
                                priv_val = ref_qs["privacy"][0]
                    if lang_val in ("zh", "en"):
                        params.append(("lang", lang_val))
                    if priv_val in ("0", "1"):
                        params.append(("privacy", priv_val))
                    return "/?" + urllib.parse.urlencode(params)

                expected_csrf = cockpit.db.get_or_create_csrf_token()
                supplied_csrf = form.get("csrf")
                if not isinstance(supplied_csrf, str) or not _safe_compare(supplied_csrf, expected_csrf):
                    if is_json:
                        self._send_json(403, {"ok": False, "error": "invalid_csrf"})
                    else:
                        self._redirect(_home_redirect_url("0", "页面会话已刷新，请重试"))
                    return

                if parsed.path == "/logout":
                    cockpit.db.bump_session_epoch()
                    cockpit.csrf_token = cockpit.db.rotate_csrf_token()
                    secure_attr = "; Secure" if self._is_https_request(runtime) else ""
                    cookie_str = (
                        f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; "
                        f"Max-Age=0{secure_attr}"
                    )
                    if is_json:
                        self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_str)])
                    else:
                        self._redirect("/login", code=303, extra_headers=[("Set-Cookie", cookie_str)])
                    return
                if parsed.path in (
                    "/api/refresh-telemetry",
                    "/api/wakeup",
                    "/api/sync-gcp-credits",
                    "/api/settings",
                    "/api/approve",
                    "/api/revise",
                    "/api/self-update",
                ):
                    cockpit.db.increment_meta_int("cockpit_user_ops")

                if parsed.path == "/api/refresh-telemetry":
                    invalidate_telemetry_cache()
                    collect_cockpit_snapshot(
                        cockpit.db,
                        cockpit.ai_hub,
                        force=True,
                        bypass_probe_cooldown=True,
                    )
                    if is_json:
                        self._send_json(200, {"ok": True, "message": "实时探针已刷新"})
                    else:
                        self._redirect(_home_redirect_url("1", "实时探针已刷新（已同步全部算力池与开源轮子状态）"))
                    return

                if parsed.path == "/api/notify-test":
                    ok, msg = send_test_message(load_secrets())
                    if is_json:
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                    else:
                        self._redirect(_home_redirect_url("1" if ok else "0", msg))
                    return

                if parsed.path == "/api/sync-gcp-credits":
                    ok, msg, parsed_gcp = sync_gcp_credits_live(cockpit.db)
                    if ok:
                        collect_cockpit_snapshot(cockpit.db, cockpit.ai_hub, force=True)
                    if is_json:
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "data": parsed_gcp})
                    else:
                        self._redirect(_home_redirect_url("1" if ok else "0", msg))
                    return

                if parsed.path == "/api/wakeup":
                    ok, msg = run_wakeup_trigger()
                    invalidate_telemetry_cache()
                    collect_cockpit_snapshot(cockpit.db, cockpit.ai_hub, force=True)
                    if is_json:
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                    else:
                        self._redirect(_home_redirect_url("1" if ok else "0", msg))
                    return

                if parsed.path == "/api/settings":
                    ok, msg = cockpit.apply_settings_form(form)
                    if is_json:
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                    else:
                        self._redirect(_home_redirect_url("1" if ok else "0", msg))
                    return

                if parsed.path == "/api/self-update":
                    ok, msg, upd_meta = perform_self_update(cockpit.db, load_secrets(), schedule_restart=True)
                    if is_json:
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg, **upd_meta})
                    else:
                        self._redirect(_home_redirect_url("1" if ok else "0", msg))
                    return

                if parsed.path == "/api/github-star":
                    ok, msg, star_data = star_github_repo(load_secrets())
                    if ok:
                        cockpit.db.set_meta("github_repo_starred", "1")
                        cockpit.db.set_meta("github_star_dismissed", "1")
                        cockpit.db.add_event("cockpit", "GITHUB_STARRED", msg)
                    if is_json:
                        self._send_json(200, {"ok": ok, "message": msg, **star_data})
                    elif ok:
                        self._redirect(_home_redirect_url("1", msg))
                    else:
                        fb_url = str(star_data.get("fallback_url") or GITHUB_REPO_URL)
                        if not fb_url.startswith(GITHUB_REPO_URL):
                            fb_url = GITHUB_REPO_URL
                        self._redirect(fb_url, code=303)
                    return

                if parsed.path == "/api/github-star-dismiss":
                    cockpit.db.set_meta("github_star_dismissed", "1")
                    if is_json:
                        self._send_json(200, {"ok": True})
                    else:
                        self._redirect("/")
                    return

                task_id = str(form.get("task_id", "")).strip()
                if parsed.path == "/api/approve":
                    ok, msg = approve_task(cockpit.db, cockpit.ai_hub, task_id)
                elif parsed.path == "/api/revise":
                    ok, msg = request_revision(cockpit.db, task_id, str(form.get("note", "")))
                else:
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                render_approval_center(cockpit.db, cockpit.ai_hub, load_secrets())
                if is_json:
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                else:
                    self._redirect(_home_redirect_url("1" if ok else "0", msg))

        return Handler

    def apply_settings_form(self, form: dict[str, Any]) -> tuple[bool, str]:
        """Validate and persist calibration/config edits safely into secrets.env."""
        patch: dict[str, str] = {}
        for key in NUMERIC_SETTINGS:
            if key not in form:
                continue
            raw_val = str(form.get(key) or "").strip()
            if not raw_val:
                patch[key] = ""
                continue
            try:
                num = float(raw_val)
                if not math.isfinite(num) or num < 0:
                    return False, f"{key} 必须是合法非负数字"
                patch[key] = f"{num:g}"
            except ValueError:
                return False, f"{key} 必须是合法数字"

        for key in TEXT_SETTINGS:
            if key in form:
                raw_text = str(form.get(key) or "").strip()
                if has_disallowed_control_chars(raw_text):
                    return False, f"{key} 不允许包含换行或控制字符"
                if key == "GEMINI_TRIAGE_MODEL" and raw_text and not _MODEL_NAME_RE.fullmatch(raw_text):
                    return False, "GEMINI_TRIAGE_MODEL 格式非法"
                if key == "FLEET_PROXY" and raw_text and not is_valid_proxy_url(raw_text, allow_socks=True):
                    return False, "FLEET_PROXY 必须是合法代理 URL（http://、https:// 或 socks5://host:port）"
                patch[key] = raw_text

        for key in SECRET_SETTINGS:
            raw_secret = str(form.get(key) or "").strip()
            if raw_secret:
                if has_disallowed_control_chars(raw_secret):
                    return False, f"{key} 不允许包含换行或控制字符"
                if key == "FLEET_NOTIFY_URLS":
                    tokens = [tok.strip() for tok in raw_secret.replace(";", ",").split(",") if tok.strip()]
                    if not tokens or any(
                        tok.startswith("-")
                        or "://" not in tok
                        or any(ch.isspace() for ch in tok)
                        or tok.split("://", 1)[0].lower() not in _ALLOWED_NOTIFY_SCHEMES
                        for tok in tokens
                    ):
                        return False, "FLEET_NOTIFY_URLS 必须是合法的通知 URL（例如 tgram://... 或 bark://...）"
                if key == "TELEGRAM_BOT_TOKEN" and not _TG_TOKEN_RE.fullmatch(raw_secret):
                    return False, "TELEGRAM_BOT_TOKEN 格式非法"
                if key == "TELEGRAM_CHAT_ID" and not _TG_CHAT_RE.fullmatch(raw_secret):
                    return False, "TELEGRAM_CHAT_ID 格式非法"
                patch[key] = raw_secret

        save_settings_patch(patch)
        updated = load_secrets()
        self.db.sync_pool_budget("paid_gemini_api", updated.paid_api_monthly_usd)
        self.db.sync_pool_budget("colab_cu", updated.colab_monthly_cu)
        self.db.sync_pool_budget("flow_credits", updated.flow_monthly_credits)
        invalidate_telemetry_cache()
        collect_cockpit_snapshot(self.db, self.ai_hub, force=True, bypass_probe_cooldown=True)
        return True, f"配置已保存并热生效（本月 API 赠金总额: ${updated.paid_api_monthly_usd:g}，外部已用校准: ${updated.paid_api_external_used_usd:g}）"

    def render_html(
        self,
        msg: str = "",
        ok_flag: str = "",
        privacy: bool | None = None,
        lang: str | None = None,
    ) -> str:
        runtime = load_secrets()
        use_privacy = runtime.fleet_privacy_mode if privacy is None else privacy
        use_lang = runtime.ui_lang if lang is None else lang
        csrf_token = self.db.get_or_create_csrf_token()
        awaiting = self.db.list_tasks(status="AWAITING_APPROVAL", limit=20)
        others = [t for t in self.db.list_tasks(limit=30) if t["status"] != "AWAITING_APPROVAL"]
        snap = collect_cockpit_snapshot(self.db, self.ai_hub, privacy=use_privacy)
        repos = list(resolve_repo_map(self.ai_hub).values())
        return render_cockpit_page(
            runtime=runtime,
            csrf_token=csrf_token,
            awaiting=awaiting,
            others=others,
            pools=snap["pools"],
            advisor=snap["advisor"],
            routing=snap.get("routing"),
            lens=snap.get("lens"),
            bridges=snap["bridges"],
            capabilities=snap.get("capabilities"),
            refreshed_at=str(snap.get("refreshed_at") or ""),
            repos=repos,
            msg=msg,
            ok_flag=ok_flag,
            privacy=use_privacy,
            lang=use_lang,
        )
