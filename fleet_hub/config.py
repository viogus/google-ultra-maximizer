"""Configuration discovery and hot-reloadable secrets loader for Google AI Ultra Maximizer (Fleet-Hub)."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
import secrets as _secrets
import shutil
import socket
import sys
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_VALID_PROXY_PREFIXES = ("http://", "https://", "socks5://")
_SECRETS_WRITE_LOCK = threading.Lock()


def has_disallowed_control_chars(val: str) -> bool:
    """Return True if val contains ASCII controls, NUL, or ASCII/Unicode line breaks."""
    if len(val.splitlines()) > 1:
        return True
    return any(ord(ch) < 32 or ch in ("\x7f", "\x85", "\u2028", "\u2029") for ch in val)


def _split_env_lines(text: str) -> list[str]:
    """Split secrets.env strictly on ASCII LF (ignoring trailing CR) without splitting on Unicode line seps."""
    return [ln.rstrip("\r") for ln in text.split("\n")]


def write_private_text(path: Path, content: str) -> None:
    """Atomically write a 0600 file without a world-readable creation window."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name in ("ultra-maximizer", "fleet-hub"):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{_secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _discover_hub_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _discover_workspace_root(hub_root: Path) -> Path:
    env_ws = os.environ.get("FLEET_WORKSPACE_ROOT", "").strip()
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    # If installed inside <workspace>/tools/fleet-hub, use <workspace>.
    if hub_root.parent.name == "tools" and (hub_root.parent.parent / "projects").is_dir():
        return hub_root.parent.parent
    return Path.home() / "workspace"


def _discover_cmd_wrapper() -> Path | None:
    """Only enable an external command wrapper when explicitly opted in via FLEET_CMD_WRAPPER."""
    env_wrap = os.environ.get("FLEET_CMD_WRAPPER", "").strip()
    if env_wrap:
        p = Path(env_wrap).expanduser()
        return p if p.exists() and os.access(p, os.X_OK) else None
    return None


def _discover_secrets_path() -> Path:
    env_path = os.environ.get("FLEET_SECRETS_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    primary = Path.home() / ".config" / "ultra-maximizer" / "secrets.env"
    legacy = Path.home() / ".config" / "fleet-hub" / "secrets.env"
    if primary.exists():
        return primary
    if legacy.exists():
        return legacy
    return primary


HUB_ROOT = _discover_hub_root()
WORKSPACE_ROOT = _discover_workspace_root(HUB_ROOT)
PROJECTS_ROOT = Path(os.environ.get("FLEET_PROJECTS_ROOT", str(WORKSPACE_ROOT / "projects"))).expanduser()
WORKTREES_ROOT = Path(os.environ.get("FLEET_WORKTREES_ROOT", str(WORKSPACE_ROOT / "worktrees"))).expanduser()
ARTIFACTS_ROOT = Path(os.environ.get("FLEET_ARTIFACTS_ROOT", str(WORKSPACE_ROOT / "agent-artifacts"))).expanduser()
STATE_DIR = Path(os.environ.get("FLEET_STATE_DIR", str(HUB_ROOT / "state"))).expanduser()
LOGS_DIR = Path(os.environ.get("FLEET_LOGS_DIR", str(HUB_ROOT / "logs"))).expanduser()
DB_PATH = STATE_DIR / "fleet.sqlite"
SECRETS_ENV_PATH = _discover_secrets_path()
DEV_EXTERNAL = _discover_cmd_wrapper()
PLAYWRIGHT_BROWSERS_DIR = os.environ.get(
    "PLAYWRIGHT_BROWSERS_PATH",
    str(WORKSPACE_ROOT / "tools" / "playwright-browsers"),
)


def wrap_cmd(cmd: list[str]) -> list[str]:
    """Prefix an external command wrapper (e.g. dev-external) if present on this machine."""
    if DEV_EXTERNAL is not None and DEV_EXTERNAL.exists():
        return [str(DEV_EXTERNAL), *cmd]
    return list(cmd)


def resolve_tool_bin(name: str, extra_candidates: tuple[Path, ...] = ()) -> Path | None:
    """Locate an external CLI binary on PATH, ~/.local/bin, or known tool directories."""
    found = shutil.which(name)
    if found:
        return Path(found)
    candidates = [
        Path.home() / ".local" / "bin" / name,
        WORKSPACE_ROOT / "tools" / "npm-global" / "bin" / name,
        *extra_candidates,
    ]
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return candidate
    return None


def detect_ai_hub() -> Path:
    """Locate the shared AI-Projects synchronization directory (Google Drive or local fallback)."""
    env_override = os.environ.get("FLEET_AI_HUB", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.exists():
            return p

    cloud_root = Path.home() / "Library" / "CloudStorage"
    if cloud_root.exists():
        for gd in sorted(cloud_root.glob("GoogleDrive-*")):
            for drive_name in ("我的云端硬盘", "My Drive"):
                candidate = gd / drive_name / "AI-Projects"
                if candidate.exists():
                    return candidate

    # Fallback via any project's .ai symlink
    if PROJECTS_ROOT.exists():
        for project_dir in sorted(PROJECTS_ROOT.iterdir()):
            symlink_ai = project_dir / ".ai"
            if symlink_ai.is_symlink():
                target = symlink_ai.resolve()
                if target.parent.exists():
                    return target.parent

    return WORKSPACE_ROOT / "AI-Projects"


@dataclass(frozen=True)
class RuntimeSecrets:
    """Hot-reloaded credentials, notification channels, and daemon settings."""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    fleet_notify_urls: str = ""
    gemini_paid_api_key: str = ""
    gemini_triage_model: str = "gemini-2.5-flash"
    fleet_port: int = 7788
    fleet_bind_host: str = "127.0.0.1"
    fleet_access_token: str = ""
    fleet_allowed_hosts: str = ""
    fleet_trust_proxy: bool = False
    scan_interval_sec: int = 8
    debounce_sec: int = 10
    max_concurrency: int = 3
    fleet_proxy: str = ""
    fleet_auto_proxy_port: int = 1082
    fleet_privacy_mode: bool = False
    ui_lang: str = "zh"
    flow_monthly_credits: float = 25000.0
    colab_monthly_cu: float = 2000.0
    paid_api_monthly_usd: float = 0.0
    paid_api_external_used_usd: float = 0.0

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    def all_notify_urls(self) -> list[str]:
        """Return deduplicated Apprise notification URLs including derived Telegram channel."""
        urls: list[str] = []
        for token in re.split(r"[,;\r\n]+", self.fleet_notify_urls):
            cleaned = token.strip()
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
        if self.telegram_enabled:
            tg_url = f"tgram://{self.telegram_bot_token}/{self.telegram_chat_id}"
            if tg_url not in urls:
                urls.append(tg_url)
        return urls

    @property
    def notify_enabled(self) -> bool:
        return bool(self.all_notify_urls())

    @property
    def paid_api_enabled(self) -> bool:
        return bool(self.gemini_paid_api_key)

    @property
    def remote_access_configured(self) -> bool:
        return len(self.fleet_access_token) >= 16

    def allowed_hosts_list(self) -> list[str]:
        """Return sanitized, deduplicated remote Host allowlist entries."""
        hosts: list[str] = []
        for raw in re.split(r"[,;\n]+", self.fleet_allowed_hosts or ""):
            item = raw.strip().lower()
            for prefix in ("https://", "http://"):
                if item.startswith(prefix):
                    item = item[len(prefix) :]
                    break
            item = item.rstrip("/")
            if not item or item == "*" or any(ch.isspace() for ch in item) or "/" in item:
                continue
            if item not in hosts:
                hosts.append(item)
        return hosts


def load_secrets(secrets_path: Path = SECRETS_ENV_PATH) -> RuntimeSecrets:
    """Parse secrets.env safely without logging secret values."""
    raw: dict[str, str] = {}
    if secrets_path.exists():
        for line in _split_env_lines(secrets_path.read_text(encoding="utf-8", errors="replace")):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            raw[k.strip()] = v.strip().strip('"').strip("'")

    def _get(key: str, default: str = "") -> str:
        return raw.get(key) or os.environ.get(key, default)

    def _int(key: str, default: int) -> int:
        val = _get(key)
        try:
            return int(val) if val else default
        except ValueError:
            return default

    def _float(key: str, default: float) -> float:
        val = _get(key)
        try:
            return float(val) if val else default
        except ValueError:
            return default

    def _bool(key: str, default: bool = False) -> bool:
        val = _get(key).lower()
        if not val:
            return default
        return val in ("1", "true", "yes", "on")

    return RuntimeSecrets(
        telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_get("TELEGRAM_CHAT_ID"),
        fleet_notify_urls=_get("FLEET_NOTIFY_URLS"),
        gemini_paid_api_key=_get("GEMINI_PAID_API_KEY"),
        gemini_triage_model=_get("GEMINI_TRIAGE_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash",
        fleet_port=_int("FLEET_PORT", 7788),
        fleet_bind_host=_get("FLEET_BIND_HOST", "127.0.0.1") or "127.0.0.1",
        fleet_access_token=_get("FLEET_ACCESS_TOKEN"),
        fleet_allowed_hosts=_get("FLEET_ALLOWED_HOSTS"),
        fleet_trust_proxy=_bool("FLEET_TRUST_PROXY", False),
        scan_interval_sec=_int("FLEET_SCAN_INTERVAL_SEC", 8),
        debounce_sec=_int("FLEET_DEBOUNCE_SEC", 10),
        max_concurrency=_int("FLEET_MAX_CONCURRENCY", 3),
        fleet_proxy=_get("FLEET_PROXY"),
        fleet_auto_proxy_port=_int("FLEET_AUTO_PROXY_PORT", 1082),
        fleet_privacy_mode=_bool("FLEET_PRIVACY_MODE", False),
        ui_lang=(_get("FLEET_LANG", "zh").lower() if _get("FLEET_LANG", "zh").lower() in ("zh", "en") else "zh"),
        flow_monthly_credits=_float("FLOW_MONTHLY_CREDITS", 25000.0),
        colab_monthly_cu=_float("COLAB_MONTHLY_CU", 2000.0),
        paid_api_monthly_usd=_float("PAID_API_MONTHLY_USD", 0.0),
        paid_api_external_used_usd=_float("PAID_API_EXTERNAL_USED_USD", 0.0),
    )


def save_settings_patch(updates: dict[str, str], secrets_path: Path = SECRETS_ENV_PATH) -> Path:
    """Safely update or append settings in secrets.env while preserving comments and untouched keys."""
    remaining: dict[str, str] = {}
    for k, v in updates.items():
        k_clean = str(k).strip()
        if not _ENV_KEY_RE.fullmatch(k_clean):
            raise ValueError(f"Invalid env key: {k!r}")
        v_clean = str(v).strip()
        if has_disallowed_control_chars(v_clean):
            raise ValueError(f"Control characters are not allowed in setting {k_clean}")
        remaining[k_clean] = v_clean

    with _SECRETS_WRITE_LOCK:
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = (
            _split_env_lines(secrets_path.read_text(encoding="utf-8", errors="replace"))
            if secrets_path.exists()
            else []
        )

        new_lines: list[str] = []
        handled: set[str] = set()

        for line in existing_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                new_lines.append(line)
                continue
            key, _ = line.split("=", 1)
            k_clean = key.strip()
            if k_clean in handled:
                continue
            if k_clean in remaining:
                handled.add(k_clean)
                val = remaining.pop(k_clean)
                if val:
                    new_lines.append(f"{k_clean}={val}")
                # If val is empty string for a non-secret calibration field, omit to reset to default
            else:
                new_lines.append(line)

        for k_clean, val in remaining.items():
            if val:
                new_lines.append(f"{k_clean}={val}")

        body = "\n".join(new_lines).rstrip("\n")
        write_private_text(secrets_path, (body + "\n") if body else "")
    return secrets_path


def is_valid_proxy_url(val: str, *, allow_socks: bool = True) -> bool:
    """Validate an outbound proxy URL without allowing whitespace, control chars, or malformed host/port."""
    cleaned = str(val or "").strip()
    if not cleaned or has_disallowed_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
        return False
    schemes = ("http", "https", "socks5") if allow_socks else ("http", "https")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in schemes or not parsed.hostname:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def _get_os_proxies() -> dict[str, str]:
    """Read OS-level proxy settings directly so ambient NO_PROXY/ALL_PROXY never shadows SystemConfiguration."""
    try:
        if sys.platform == "darwin" and hasattr(urllib.request, "getproxies_macosx_sysconf"):
            res = urllib.request.getproxies_macosx_sysconf()
            return dict(res) if isinstance(res, Mapping) else {}
        if sys.platform == "win32" and hasattr(urllib.request, "getproxies_registry"):
            res = urllib.request.getproxies_registry()
            return dict(res) if isinstance(res, Mapping) else {}
    except Exception:
        pass
    return {}


def _normalize_socks_proxy(raw_val: str) -> str:
    cleaned = str(raw_val or "").strip()
    if cleaned.lower().startswith("socks://"):
        cleaned = "socks5://" + cleaned[len("socks://") :]
    if is_valid_proxy_url(cleaned, allow_socks=True) and cleaned.lower().startswith("socks5://"):
        return cleaned
    return ""


def resolve_effective_proxy(
    secrets: RuntimeSecrets,
    base_env: Mapping[str, str] | None = None,
) -> tuple[str, bool, str]:
    """Resolve outbound proxy as (http_proxy_url, is_explicit, socks_url).

    Index 0 is strictly http:// or https:// (safe for urllib.request.ProxyHandler).
    Index 2 carries optional socks5:// URL without inventing SOCKS5 on HTTP-only OS proxies.
    """
    explicit_proxy = str(secrets.fleet_proxy or "").strip()
    if explicit_proxy:
        if not is_valid_proxy_url(explicit_proxy, allow_socks=True):
            return "", False, ""
        if explicit_proxy.lower().startswith("socks5://"):
            return "", True, explicit_proxy
        parsed = urllib.parse.urlsplit(explicit_proxy)
        socks_url = ""
        if parsed.scheme.lower() == "http" and parsed.hostname == "127.0.0.1" and parsed.port is not None:
            socks_url = f"socks5://127.0.0.1:{parsed.port}"
        return explicit_proxy, True, socks_url

    env_map = os.environ if base_env is None else base_env
    env_http = ""
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        cand = str(env_map.get(key) or "").strip()
        if is_valid_proxy_url(cand, allow_socks=False):
            env_http = cand
            break
    env_socks = ""
    for key in ("ALL_PROXY", "all_proxy"):
        cand = _normalize_socks_proxy(str(env_map.get(key) or ""))
        if cand:
            env_socks = cand
            break
    if env_http or env_socks:
        return env_http, False, env_socks

    if secrets.fleet_auto_proxy_port > 0:
        sys_proxies = _get_os_proxies()
        if isinstance(sys_proxies, Mapping):
            raw_http = str(sys_proxies.get("https") or sys_proxies.get("http") or "").strip()
            http_cand = raw_http if is_valid_proxy_url(raw_http, allow_socks=False) else ""
            socks_cand = _normalize_socks_proxy(str(sys_proxies.get("socks5") or sys_proxies.get("socks") or ""))
            if http_cand or socks_cand:
                return http_cand, False, socks_cand

        try:
            with socket.create_connection(("127.0.0.1", secrets.fleet_auto_proxy_port), timeout=0.35):
                auto_http = f"http://127.0.0.1:{secrets.fleet_auto_proxy_port}"
                return auto_http, False, f"socks5://127.0.0.1:{secrets.fleet_auto_proxy_port}"
        except OSError:
            pass

    return "", False, ""


def build_proxy_env(secrets: RuntimeSecrets, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return subprocess environment populated with resolved outbound proxy and local loopback exemptions."""
    env = dict(os.environ if base_env is None else base_env)
    proxy, explicit, socks_url = resolve_effective_proxy(secrets, env)
    if explicit:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            if proxy:
                env[k] = proxy
            else:
                env.pop(k, None)
        for k in ("ALL_PROXY", "all_proxy"):
            if socks_url:
                env[k] = socks_url
            else:
                env.pop(k, None)
    else:
        if proxy:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env.setdefault(k, proxy)
        if socks_url:
            for k in ("ALL_PROXY", "all_proxy"):
                env.setdefault(k, socks_url)
    env.setdefault("NO_PROXY", "127.0.0.1,localhost")
    env.setdefault("no_proxy", "127.0.0.1,localhost")
    return env


def mask_email(email: str, privacy: bool = False) -> str:
    """Mask email when privacy mode is enabled for public demos/screenshots."""
    if not email or not privacy or "@" not in email:
        return email
    local, domain = email.split("@", 1)
    prefix = local[:1] if local else "*"
    return f"{prefix}***@{domain}"


_GDRIVE_EMAIL_RE = re.compile(r"GoogleDrive-([^/\\\s]+)")
_INLINE_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_path(path_str: str, privacy: bool = False) -> str:
    """Replace user home directory prefix with ~ and mask embedded Drive emails when privacy mode is enabled."""
    if not privacy or not path_str:
        return path_str
    home_str = str(Path.home())
    out = path_str
    if out == home_str or out.startswith(home_str + os.sep) or out.startswith(home_str + "/"):
        out = "~" + out[len(home_str) :]
    return _GDRIVE_EMAIL_RE.sub(lambda m: "GoogleDrive-" + mask_email(m.group(1), privacy=True), out)


def redact_text_privacy(text: str, privacy: bool = False) -> str:
    """Redact user home paths, GoogleDrive mount emails, and inline emails when privacy mode is enabled."""
    if not privacy or not text:
        return text
    home_str = str(Path.home())
    home_pat = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(home_str)}(?=$|[/\\\s\"'`),;:])")
    out = home_pat.sub("~", text)
    out = _GDRIVE_EMAIL_RE.sub(lambda m: "GoogleDrive-" + mask_email(m.group(1), privacy=True), out)
    return _INLINE_EMAIL_RE.sub(lambda m: mask_email(m.group(0), privacy=True), out)
