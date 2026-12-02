"""Multi-channel passive notifier powered by Apprise (replacing custom polling scripts)."""

from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import RuntimeSecrets, resolve_tool_bin, wrap_cmd
from .db import FleetDB

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_CREDENTIAL_URI_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
_ALLOWED_NOTIFY_SCHEMES = frozenset(
    {
        "tgram",
        "telegram",
        "bark",
        "discord",
        "slack",
        "lark",
        "feishu",
        "dingtalk",
        "wecom",
        "ntfy",
        "pover",
        "pushover",
        "gotify",
        "msteams",
        "matrix",
        "mailto",
        "mailtos",
        "pbul",
        "pushsafer",
        "signal",
        "whatsapp",
    }
)
_TG_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_TG_CHAT_RE = re.compile(r"^(?:-?\d+|@[A-Za-z0-9_]{5,})$")


def _resolved_proxy(secrets: RuntimeSecrets) -> str:
    proxy = secrets.fleet_proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if not proxy and secrets.fleet_auto_proxy_port > 0:
        try:
            with socket.create_connection(("127.0.0.1", secrets.fleet_auto_proxy_port), timeout=0.3):
                proxy = f"http://127.0.0.1:{secrets.fleet_auto_proxy_port}"
        except OSError:
            proxy = ""
    return proxy


def _proxy_env(secrets: RuntimeSecrets) -> dict[str, str]:
    env = dict(os.environ)
    explicit = bool(secrets.fleet_proxy)
    proxy = _resolved_proxy(secrets)
    if proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            if explicit:
                env[k] = proxy
            else:
                env.setdefault(k, proxy)
    env.setdefault("NO_PROXY", "127.0.0.1,localhost")
    env.setdefault("no_proxy", "127.0.0.1,localhost")
    return env


def _safe_notify_urls(urls: list[str]) -> list[str]:
    """Filter out option-like arguments, malformed URLs, or non-messaging schemes."""
    safe: list[str] = []
    for u in urls:
        if not u or u.startswith("-") or any(ch.isspace() for ch in u) or not _URL_SCHEME_RE.match(u):
            continue
        scheme = u.split("://", 1)[0].lower()
        if scheme not in _ALLOWED_NOTIFY_SCHEMES:
            continue
        safe.append(u)
    return safe


def _scrub_secrets(text: str, secrets: RuntimeSecrets) -> str:
    """Redact notification URLs, bot tokens, and URI credentials from error/log strings."""
    cleaned = str(text or "")
    for secret_val in [*secrets.all_notify_urls(), secrets.telegram_bot_token]:
        if secret_val:
            cleaned = cleaned.replace(secret_val, "<redacted>")
    cleaned = _CREDENTIAL_URI_RE.sub(
        lambda m: f"{m.group(0).split('://', 1)[0]}://<redacted>",
        cleaned,
    )
    return cleaned


def send_notification(secrets: RuntimeSecrets, title: str, body: str) -> tuple[bool, str]:
    """Dispatch notification via `apprise` CLI across all configured channels (Telegram/Bark/Slack/...)."""
    urls = _safe_notify_urls(secrets.all_notify_urls())
    if not urls:
        return False, "未配置合法通知通道（请填写 secrets.env 中的 FLEET_NOTIFY_URLS 或 TELEGRAM_*）"

    apprise_bin = resolve_tool_bin("apprise")
    if apprise_bin is not None:
        cfg_dir = Path(tempfile.gettempdir())
        cfg_path = cfg_dir / f".fleet-apprise-{os.getpid()}-{_secrets.token_hex(6)}.txt"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(cfg_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(urls) + "\n")
            os.chmod(cfg_path, 0o600)
            cmd = wrap_cmd([str(apprise_bin), "-t", title, "-b", body, "--config", str(cfg_path)])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=_proxy_env(secrets))
            if proc.returncode == 0:
                return True, f"Apprise 已推送至 {len(urls)} 个通道"
            err = _scrub_secrets((proc.stderr or proc.stdout).strip(), secrets)
            return False, f"Apprise 推送失败: {err[:300]}"
        except subprocess.TimeoutExpired:
            return False, "Apprise 推送超时"
        except (subprocess.SubprocessError, OSError) as exc:
            return False, f"Apprise 执行异常: {_scrub_secrets(str(exc), secrets)[:200]}"
        finally:
            try:
                cfg_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Fallback direct Telegram Bot API only if apprise is absent and Telegram creds are provided.
    if secrets.telegram_enabled:
        url = f"https://api.telegram.org/bot{secrets.telegram_bot_token}/sendMessage"
        data = json.dumps({"chat_id": secrets.telegram_chat_id, "text": f"{title}\n\n{body}"}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        proxy = _resolved_proxy(secrets)
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if proxy
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=15) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            return bool(res.get("ok")), "Telegram 推送成功" if res.get("ok") else _scrub_secrets(str(res), secrets)[:200]
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            return False, f"Telegram 推送失败: {_scrub_secrets(str(exc), secrets)[:200]}"

    return False, "未找到 apprise CLI，请安装 `uv tool install apprise`"


def send_test_message(secrets: RuntimeSecrets) -> tuple[bool, str]:
    """Send a connectivity smoke-test notification."""
    return send_notification(
        secrets,
        "Google AI Ultra Maximizer · 测试通知",
        "推送通道连接成功！后续仅在需要审批或配额清零预警时通知；日常编码与代理编排直接使用原生 Antigravity 2.0。",
    )


def notify_awaiting_approval(db: FleetDB, secrets: RuntimeSecrets, task: dict[str, Any]) -> bool:
    """Send one passive alert per awaiting task (interactive review lives in Cockpit)."""
    if not secrets.notify_enabled:
        return False
    if int(task.get("tg_message_id") or 0) > 0:
        return False

    summary_diff = (task.get("diff_stat") or "").strip().splitlines()[-1:] or [""]
    body = (
        f"项目: [{task['project']}] {task['title']}\n"
        f"工单: {task['task_id']}\n"
        f"分支: {task['branch_name']} ({task['head_sha'][:8]})\n"
        f"改动: {summary_diff[0][:120]}\n"
        f"驾驶舱: http://127.0.0.1:{secrets.fleet_port}"
    )
    ok, msg = send_notification(secrets, f"🟡 待拍板工单 [{task['project']}]", body)
    if ok:
        db.update_task_fields(task["task_id"], tg_message_id=1)
        db.add_event(task["task_id"], "NOTIFY_SENT", msg)
        return True
    db.add_event(task["task_id"], "NOTIFY_ERR", msg)
    return False
