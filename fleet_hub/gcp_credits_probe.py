#!/usr/bin/env python3
"""Headless Google Cloud Billing Credits table probe (zero hardcoded account IDs)."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
import contextlib
import json
import os
import platform
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MONEY_RE = re.compile(r"-?[\d,]+(?:\.\d+)?")
CN_DATE_RE = re.compile(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})")
_LOCK_ERROR_MARKERS = (
    "processsingleton",
    "profile is already in use",
    "profile directory is already in use",
    "singletonlock",
)
_DARWIN_CHROME_BETA_PATH = Path("/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta")


def _parse_money(text: str) -> float | None:
    cleaned = text.replace("\u00a0", " ").strip()
    m = MONEY_RE.search(cleaned)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _parse_date_iso(text: str) -> str:
    raw = text.strip()
    if not raw or raw in ("—", "-", "--"):
        return ""
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%Y/%m/%d", "%d %b %Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = CN_DATE_RE.search(raw)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return raw


def parse_gcp_credits_table(
    headers: list[str],
    rows: list[list[str]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Parse extracted GCP Console Credits table headers & rows into normalized grant balances."""
    norm_headers = [h.strip().lower() for h in headers]

    def _col(candidates: tuple[str, ...], default_idx: int) -> int:
        for i, h in enumerate(norm_headers):
            if any(c in h for c in candidates):
                return i
        return default_idx

    idx_name = _col(("credit name", "名称"), 0)
    idx_status = _col(("status", "状态"), 1)
    idx_rem = _col(("remaining value", "剩余价值", "剩余金额"), 3)
    idx_orig = _col(("original value", "原始价值", "原始金额"), 4)
    idx_start = _col(("start date", "开始日期"), 8)
    idx_end = _col(("end date", "结束日期", "到期"), 9)

    cur_date = (now or datetime.now(timezone.utc)).date()
    grants: list[dict[str, Any]] = []
    remaining_total = 0.0
    original_total = 0.0

    for row in rows:
        if len(row) <= max(idx_status, idx_rem, idx_orig):
            continue
        status = row[idx_status].strip()
        if status.lower() not in ("available", "active", "可用", "有效"):
            continue
        rem = _parse_money(row[idx_rem])
        orig = _parse_money(row[idx_orig])
        if rem is None or orig is None:
            continue

        name = row[idx_name].strip() if idx_name < len(row) else "Cloud Credit"
        start_iso = _parse_date_iso(row[idx_start]) if idx_start < len(row) else ""
        end_iso = _parse_date_iso(row[idx_end]) if idx_end < len(row) else ""
        days_left: int | None = None
        if re.match(r"^\d{4}-\d{2}-\d{2}$", end_iso):
            try:
                end_dt = datetime.strptime(end_iso, "%Y-%m-%d").date()
                days_left = (end_dt - cur_date).days
            except ValueError:
                days_left = None

        used = max(0.0, round(orig - rem, 4))
        remaining_total += rem
        original_total += orig
        grants.append(
            {
                "name": name,
                "status": status,
                "remaining": round(rem, 2),
                "original": round(orig, 2),
                "used": round(used, 2),
                "start_date": start_iso,
                "end_date": end_iso,
                "days_left": days_left,
            }
        )

    remaining_total = round(remaining_total, 2)
    original_total = round(original_total, 2)
    used_total = max(0.0, round(original_total - remaining_total, 2))

    # Find earliest-expiring grant that still has balance
    expiring = [g for g in grants if g["remaining"] > 0 and isinstance(g["days_left"], int)]
    earliest_grant = min(expiring, key=lambda g: g["days_left"]) if expiring else None

    return {
        "status": "ok",
        "currency_symbol": "$",
        "remaining_total": remaining_total,
        "original_total": original_total,
        "used_total": used_total,
        "active_grants_count": len(grants),
        "earliest_grant": earliest_grant,
        "grants": sorted(grants, key=lambda g: (g["end_date"] or "9999-12-31", g["remaining"])),
        "fetched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }


def _resolve_profile_dir() -> tuple[Path, str]:
    """Locate usable Chrome/Playwright Google session profile across macOS/Linux."""
    dedicated = Path.home() / ".config" / "ultra-maximizer" / "gcp-profile"
    if (
        (dedicated / ".gcp_authenticated").exists()
        or (dedicated / "Default" / "Cookies").exists()
        or (dedicated / "Cookies").exists()
    ):
        return dedicated, "chromium"

    try:
        from gflow_cli import profile_store
        from gflow_cli.browser_manager import channel_for_profile
        from gflow_cli.config import get_settings

        settings = get_settings()
        pname = profile_store.resolve_profile(None)
        pdir = settings.profile_subdir(pname)
        if pdir.exists():
            return pdir, (channel_for_profile(pdir) or "chromium")
    except Exception:
        pass

    sys_name = platform.system()
    candidates = (
        [Path.home() / "Library" / "Application Support" / "gflow-cli" / "profile_default"]
        if sys_name == "Darwin"
        else [
            Path.home() / ".config" / "gflow-cli" / "profile_default",
            Path.home() / ".local" / "share" / "gflow-cli" / "profile_default",
        ]
    )
    for cand in candidates:
        if cand.exists():
            return cand, ("chrome" if sys_name == "Darwin" else "chromium")

    return dedicated, "chromium"


def _is_profile_lock_error(exc: BaseException) -> bool:
    """Return True when an exception indicates Chromium profile contention/locking."""
    if exc.__class__.__name__ == "ProfileLockedError":
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _LOCK_ERROR_MARKERS)


def _find_installed_playwright_chromium(
    headless: bool,
    browsers_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate the highest-revision installed Playwright headless shell or Chromium binary."""
    search_dirs: list[Path] = []
    if browsers_dir is not None:
        search_dirs.append(browsers_dir)
    else:
        env_map = os.environ if env is None else env
        env_dir = str(env_map.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
        if env_dir and env_dir != "0":
            search_dirs.append(Path(env_dir).expanduser())
        os_default = (
            Path.home() / "Library" / "Caches" / "ms-playwright"
            if platform.system() == "Darwin"
            else Path.home() / ".cache" / "ms-playwright"
        )
        if os_default not in search_dirs:
            search_dirs.append(os_default)

    existing_dirs = [d for d in search_dirs if d.is_dir()]
    if not existing_dirs:
        return None

    def _sorted_rev_dirs(base_dir: Path, prefix: str) -> list[Path]:
        pat = re.compile(rf"^{re.escape(prefix)}(\d+)$")
        matches: list[tuple[int, Path]] = []
        try:
            for entry in base_dir.iterdir():
                if not entry.is_dir():
                    continue
                m = pat.match(entry.name)
                if m:
                    matches.append((int(m.group(1)), entry))
        except OSError:
            return []
        matches.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in matches]

    def _find_exec(rev_dir: Path, names: tuple[str, ...]) -> str | None:
        for exe_name in names:
            try:
                cands = sorted(rev_dir.rglob(exe_name))
            except OSError:
                continue
            for cand in cands:
                try:
                    if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
                        return str(cand)
                except OSError:
                    continue
        return None

    if headless:
        shell_names = ("chrome-headless-shell.exe", "chrome-headless-shell") if os.name == "nt" else ("chrome-headless-shell",)
        for base_dir in existing_dirs:
            for rev_dir in _sorted_rev_dirs(base_dir, "chromium_headless_shell-"):
                found = _find_exec(rev_dir, shell_names)
                if found:
                    return found

    full_names = ("Google Chrome for Testing", "Chromium", "chrome.exe", "chrome")
    for base_dir in existing_dirs:
        for rev_dir in _sorted_rev_dirs(base_dir, "chromium-"):
            found = _find_exec(rev_dir, full_names)
            if found:
                return found
    return None


def _build_launch_candidates(
    channel: str | None,
    headless: bool,
    sys_name: str | None = None,
    env: Mapping[str, str] | None = None,
    browsers_dir: Path | None = None,
    chrome_beta_path: Path | None = None,
) -> list[dict[str, str]]:
    """Build ordered browser launch override dicts, preferring Chrome Beta and avoiding stale revisions."""
    env_map = os.environ if env is None else env
    system = sys_name or platform.system()
    candidates: list[dict[str, str]] = []

    def _append(item: dict[str, str]) -> None:
        if item not in candidates:
            candidates.append(item)

    binary_keys = ("GCP_PROBE_CHROME_BINARY",) if channel == "chromium" else ("GCP_PROBE_CHROME_BINARY", "CHROME_BINARY")
    for key in binary_keys:
        raw = str(env_map.get(key) or "").strip()
        if raw and Path(raw).expanduser().is_file():
            _append({"executable_path": str(Path(raw).expanduser())})

    if system == "Darwin" and channel == "chrome":
        beta_bin = chrome_beta_path or _DARWIN_CHROME_BETA_PATH
        if beta_bin.is_file():
            _append({"channel": "chrome-beta"})

    if channel and channel != "chromium":
        _append({"channel": channel})

    _append({})

    discovered = _find_installed_playwright_chromium(headless=headless, browsers_dir=browsers_dir, env=env_map)
    if discovered:
        _append({"executable_path": discovered})

    return candidates


@contextlib.asynccontextmanager
async def _optional_lease(profile_dir: Path, *, enabled: bool = True):
    if not enabled:
        yield
        return
    try:
        from gflow_cli.profile_lease import ProfileLease
    except ImportError:
        yield
        return

    lease = ProfileLease(profile_dir)
    if hasattr(lease, "try_acquire"):
        if not lease.try_acquire():
            try:
                from gflow_cli.errors import ProfileLockedError

                raise ProfileLockedError(f"profile {profile_dir} is locked")
            except ImportError:
                raise RuntimeError(f"profile {profile_dir} is already in use")
        try:
            yield
        finally:
            lease.release()
        return

    async with lease:
        yield


def _proxy_kwargs() -> dict[str, Any]:
    proxy = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or ""
    ).strip()
    if proxy and (proxy.startswith("http://") or proxy.startswith("https://") or proxy.startswith("socks5://")):
        return {"proxy": {"server": proxy}}
    return {}


def _browser_launch_args(is_gflow_profile: bool = False) -> list[str]:
    args = ["--disable-blink-features=AutomationControlled"]
    allow_plain = os.environ.get("FLEET_ALLOW_PLAINTEXT_COOKIE_STORE", "").strip().lower() in ("1", "true", "yes")
    disable_gflow_basic = os.environ.get("FLEET_DISABLE_GFLOW_BASIC_STORE", "").strip().lower() in ("1", "true", "yes")
    if allow_plain or (is_gflow_profile and not disable_gflow_basic):
        args.insert(0, "--password-store=basic")
    return args


def _browser_ignore_default_args(is_gflow_profile: bool = False) -> list[str]:
    """Keep unattended headless stability (0700 dir) by default; opt into OS Keychain via FLEET_USE_OS_KEYCHAIN=1."""
    if is_gflow_profile:
        return []
    if os.environ.get("FLEET_USE_OS_KEYCHAIN", "").strip().lower() in ("1", "true", "yes"):
        return ["--password-store=basic", "--use-mock-keychain"]
    return []


async def _run_probe(login_mode: bool = False) -> dict[str, Any]:
    dedicated_dir = Path.home() / ".config" / "ultra-maximizer" / "gcp-profile"
    profile_dir, channel = _resolve_profile_dir()
    if login_mode:
        profile_dir = dedicated_dir
        channel = "chromium"
    is_gflow_profile = (not login_mode) and (profile_dir != dedicated_dir)

    if not login_mode and profile_dir == dedicated_dir:
        has_dedicated = (
            (dedicated_dir / ".gcp_authenticated").exists()
            or (dedicated_dir / "Default" / "Cookies").exists()
            or (dedicated_dir / "Cookies").exists()
        )
        if not has_dedicated:
            return {
                "status": "needs_login",
                "reason": "Google Cloud Console sign-in required; run `ultra gcp-login` once.",
            }

    from playwright.async_api import async_playwright

    profile_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
        if profile_dir.parent.name in ("ultra-maximizer", "fleet-hub"):
            os.chmod(profile_dir.parent, 0o700)
    except OSError:
        pass

    account_id = os.environ.get("GCP_BILLING_ACCOUNT_ID", "").strip()
    target_url = (
        f"https://console.cloud.google.com/billing/{account_id}/credits?hl=en"
        if account_id and re.fullmatch(r"[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}", account_id)
        else "https://console.cloud.google.com/billing/credits?hl=en"
    )

    headless = not login_mode
    base_launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "args": _browser_launch_args(is_gflow_profile=is_gflow_profile),
        **_proxy_kwargs(),
    }
    ignore_defaults = _browser_ignore_default_args(is_gflow_profile=is_gflow_profile)
    if ignore_defaults:
        base_launch_kwargs["ignore_default_args"] = ignore_defaults
    busy_result = {
        "status": "busy",
        "reason": (
            "Google browser profile is currently locked by another task (e.g. gflow); "
            "retry after it finishes or run `ultra gcp-login` to create a dedicated GCP profile."
        ),
    }

    try:
        async with _optional_lease(profile_dir, enabled=is_gflow_profile):
            async with async_playwright() as pw:
                ctx = None
                last_exc: Exception | None = None
                for candidate in _build_launch_candidates(channel, headless=headless):
                    try:
                        ctx = await pw.chromium.launch_persistent_context(**base_launch_kwargs, **candidate)
                        break
                    except Exception as exc:
                        if _is_profile_lock_error(exc):
                            return busy_result
                        last_exc = exc
                if ctx is None:
                    if last_exc is not None:
                        raise last_exc
                    raise RuntimeError("No usable Chromium browser found")

                try:
                    page = await ctx.new_page()
                    await page.goto(target_url, wait_until="domcontentloaded", timeout=30000 if login_mode else 20000)

                    deadline = time.monotonic() + (180.0 if login_mode else 14.0)
                    headers: list[str] = []
                    rows: list[list[str]] = []

                    while time.monotonic() < deadline:
                        cur_url = page.url.lower()
                        if "accounts.google.com" in cur_url or "signin" in cur_url:
                            if not login_mode:
                                return {
                                    "status": "needs_login",
                                    "reason": "Google Cloud Console sign-in required; run `ultra gcp-login` once.",
                                }
                            await page.wait_for_timeout(500)
                            continue

                        try:
                            table_data = await page.evaluate(
                                """() => {
                                    const headers = Array.from(document.querySelectorAll('th, [role="columnheader"]'))
                                      .map(el => (el.innerText || '').trim());
                                    const rows = Array.from(document.querySelectorAll('tbody tr, [role="row"]'))
                                      .map(r => Array.from(r.querySelectorAll('td, [role="cell"], [role="gridcell"]'))
                                        .map(c => (c.innerText || '').trim()))
                                      .filter(r => r.length >= 4);
                                    return { headers, rows };
                                }"""
                            )
                        except Exception:
                            await page.wait_for_timeout(500)
                            continue
                        headers = table_data.get("headers") or []
                        rows = table_data.get("rows") or []
                        if headers and any("$" in cell or "available" in cell.lower() for r in rows for cell in r):
                            break
                        await page.wait_for_timeout(500)

                    if not rows:
                        return {
                            "status": "empty",
                            "reason": "No billing credit rows found (check billing permissions or run `ultra gcp-login`).",
                        }
                    result = parse_gcp_credits_table(headers, rows)
                    if profile_dir == dedicated_dir:
                        try:
                            marker = dedicated_dir / ".gcp_authenticated"
                            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                            os.close(fd)
                        except OSError:
                            pass
                    return result
                finally:
                    await ctx.close()
    except Exception as exc:
        if _is_profile_lock_error(exc):
            return busy_result
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Headless GCP Billing Credits Probe")
    parser.add_argument("--login", action="store_true", help="Open headed browser once to authenticate GCP profile")
    args = parser.parse_args()
    try:
        res = asyncio.run(_run_probe(login_mode=args.login))
    except Exception as exc:
        res = {"status": "error", "reason": str(exc)[:300]}
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
