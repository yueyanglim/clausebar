#!/usr/bin/env python3
"""
ClauseBar — Claude Code usage widget for Windows system tray.

Fetches real-time usage from the Claude.ai internal API:
  GET /api/organizations/{org_id}/usage
  → five_hour.utilization   (session %)
  → five_hour.resets_at     (exact reset time)
  → seven_day.utilization   (weekly %)
  → seven_day.resets_at     (weekly reset)

The sessionKey cookie is extracted automatically from Chrome/Edge —
no manual setup needed.  Falls back to the manual "Enter Session Key"
dialog only if neither browser is signed into claude.ai.
"""

import sys
import json
import threading
import time
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import pystray
    from pystray import MenuItem as item, Menu
    from PIL import Image, ImageDraw, ImageFont
    from curl_cffi import requests
    import browser_cookie3
except ImportError:
    print("Missing dependencies. Run:  pip install pystray Pillow curl-cffi browser-cookie3")
    sys.exit(1)

# Shared HTTP session that impersonates Chrome's TLS fingerprint.
# This is required to pass Cloudflare's bot detection on claude.ai.
_http = requests.Session(impersonate="chrome131")

# ── Constants ────────────────────────────────────────────────────────────────

REFRESH_SECS = 10
ALERT_LEVELS = [50, 75, 90]
API_BASE     = "https://claude.ai/api"

CONFIG_PATH  = Path.home() / ".clausebar.json"

# ── Shared state ─────────────────────────────────────────────────────────────

state = {
    "session_key":   "",
    "org_id":        "",
    "session_pct":   0.0,
    "session_reset": None,   # datetime (UTC-aware)
    "weekly_pct":    0.0,
    "weekly_reset":  None,   # datetime (UTC-aware)
    "alerts_fired":  set(),
    "last_error":    "",
}

# ── Config ────────────────────────────────────────────────────────────────────

def load_config() -> None:
    manually_set = False
    if CONFIG_PATH.exists():
        try:
            d = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            state["session_key"] = d.get("session_key", "")
            state["org_id"]      = d.get("org_id", "")
            manually_set         = bool(d.get("manually_set", False))
        except Exception:
            pass

    # Only use browser cookie if the user has NOT manually entered a key.
    # A manually entered key always takes priority.
    if not manually_set:
        live_key = auto_get_session_key()
        if live_key and live_key != state["session_key"]:
            state["session_key"] = live_key
            state["org_id"] = ""   # force org re-fetch for the new session
            save_config()


def save_config(manually_set: bool = False) -> None:
    try:
        existing_manually_set = False
        if CONFIG_PATH.exists():
            try:
                d = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                existing_manually_set = bool(d.get("manually_set", False))
            except Exception:
                pass
        CONFIG_PATH.write_text(
            json.dumps({"session_key":   state["session_key"],
                        "org_id":        state["org_id"],
                        "manually_set":  manually_set or existing_manually_set}, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def auto_get_session_key() -> str:
    """
    Read the claude.ai sessionKey cookie from Chrome, then Edge.
    browser-cookie3 handles DPAPI decryption and DB locking transparently.
    Returns the cookie value string, or '' on any failure.
    """
    for loader in (browser_cookie3.chrome, browser_cookie3.edge):
        try:
            for cookie in loader(domain_name="claude.ai"):
                if cookie.name == "sessionKey":
                    return cookie.value
        except Exception:
            continue
    return ""


# ── Claude.ai API ─────────────────────────────────────────────────────────────

def _api_headers() -> dict:
    return {
        "Cookie":          f"sessionKey={state['session_key']}",
        "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/131.0.0.0 Safari/537.36",
        "Referer":         "https://claude.ai/",
        "Origin":          "https://claude.ai",
        "Accept":          "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "sec-fetch-site":  "same-origin",
        "sec-fetch-mode":  "cors",
        "sec-fetch-dest":  "empty",
    }


def _fetch_org_id() -> str:
    r = _http.get(f"{API_BASE}/account", headers=_api_headers(), timeout=10)
    r.raise_for_status()
    return r.json()["memberships"][0]["organization"]["uuid"]


def read_usage() -> bool:
    """
    Pull live data from Claude.ai.  Populates state in-place.
    Returns True on success, False on error.
    """
    try:
        # Refresh session key from browser on every cycle (handles key rotation)
        live_key = auto_get_session_key()
        if live_key and live_key != state["session_key"]:
            state["session_key"] = live_key
            state["org_id"] = ""
            save_config()

        if not state["session_key"]:
            state["last_error"] = "Not signed in to claude.ai"
            return False

        if not state["org_id"]:
            state["org_id"] = _fetch_org_id()
            save_config()

        r = _http.get(
            f"{API_BASE}/organizations/{state['org_id']}/usage",
            headers=_api_headers(),
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()

        five_h  = data.get("five_hour",  {})
        seven_d = data.get("seven_day",  {})

        state["session_pct"] = float(five_h.get("utilization",  0))
        state["weekly_pct"]  = float(seven_d.get("utilization", 0))

        for key, raw in [("session_reset", five_h.get("resets_at")),
                         ("weekly_reset",  seven_d.get("resets_at"))]:
            state[key] = datetime.fromisoformat(raw) if raw else None

        state["last_error"] = ""
        return True

    except requests.HTTPError as e:
        print(f"[DEBUG] HTTP {e.response.status_code} from {e.response.url}")
        print(f"[DEBUG] Response body: {e.response.text[:300]}")
        if e.response.status_code in (401, 403):
            # Check whether this was a manually-entered key
            manually_set = False
            if CONFIG_PATH.exists():
                try:
                    d = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                    manually_set = bool(d.get("manually_set", False))
                except Exception:
                    pass

            if manually_set:
                # Don't clear a hand-pasted key — it may just be stale from the
                # browser cache.  Give the user actionable guidance instead.
                try:
                    body_preview = e.response.text[:40]
                except Exception:
                    body_preview = ""
                state["last_error"] = f"HTTP {e.response.status_code} — {body_preview}"
                if _icon_ref:
                    _icon_ref.notify(
                        "The session key was rejected.\n\n"
                        "To fix:\n"
                        "  1. Open claude.ai, log out, then log back in\n"
                        "  2. Press F12 → Application → Cookies → claude.ai\n"
                        "  3. Copy the NEW sessionKey value\n"
                        "  4. Right-click tray icon → Enter Session Key",
                        title="ClauseBar — Key Rejected",
                    )
            else:
                # Auto-extracted key expired — clear it so next cycle re-fetches
                state["session_key"] = ""
                state["org_id"]      = ""
                save_config()
                state["last_error"]  = "Session expired"
                if _icon_ref:
                    _icon_ref.notify(
                        "Your Claude session has expired.\n"
                        "Right-click the tray icon > Enter Session Key.",
                        title="ClauseBar — Session Expired",
                    )
        else:
            state["last_error"] = f"HTTP {e.response.status_code}"
    except Exception as e:
        state["last_error"] = str(e)[:80]

    return False


# ── Icon ──────────────────────────────────────────────────────────────────────

def _pick_font(size: int):
    for path in [r"C:\Windows\Fonts\arialbd.ttf",
                 r"C:\Windows\Fonts\arial.ttf",
                 r"C:\Windows\Fonts\segoeui.ttf"]:
        try:
            return ImageFont.truetype(path, size)
        except (IOError, OSError):
            pass
    return ImageFont.load_default()


def make_icon(pct: float, configured: bool = True) -> Image.Image:
    """
    64×64 solid-colour square with percentage centred in white.
    7-band colour scale from bright green → deep red across the full 0-100% range.
    """
    sz = 64

    if not configured:
        bg = (90, 90, 90)
    elif pct < 15:
        bg = (27, 158, 62)    # bright green
    elif pct < 30:
        bg = (100, 180, 40)   # yellow-green
    elif pct < 50:
        bg = (210, 200, 0)    # yellow
    elif pct < 65:
        bg = (245, 152, 0)    # amber
    elif pct < 80:
        bg = (230, 81, 0)     # orange
    elif pct < 90:
        bg = (198, 40, 40)    # red
    else:
        bg = (136, 14, 79)    # deep crimson

    img = Image.new("RGBA", (sz, sz), bg + (255,))
    d   = ImageDraw.Draw(img)

    label = "?" if not configured else f"{min(int(pct), 99)}%"
    # Use a larger font for 2-char labels, slightly smaller for 3-char "99%"
    font_size = 34 if len(label) <= 2 else 28
    font  = _pick_font(font_size)
    bb    = d.textbbox((0, 0), label, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    d.text(((sz - tw) // 2 - bb[0], (sz - th) // 2 - bb[1]),
           label, fill="white", font=font)

    return img


# ── Tooltip ───────────────────────────────────────────────────────────────────

def _fmt_remaining(dt: datetime | None) -> str:
    if dt is None:
        return "unknown"
    remaining = max(dt - datetime.now(timezone.utc), timedelta(0))
    h, rem = divmod(int(remaining.total_seconds()), 3600)
    m = rem // 60
    return f"{h}h {m}m" if h else f"{m}m"


def _fmt_weekly_reset(dt: datetime | None) -> str:
    if dt is None:
        return "unknown"
    local = dt.astimezone()   # convert to local time
    day   = local.strftime("%a")
    hr    = local.strftime("%I").lstrip("0") or "12"
    ampm  = local.strftime("%p")
    return f"{day} {hr}{ampm}"


def build_tooltip() -> str:
    if not state["session_key"]:
        return "ClauseBar\nNot signed in to claude.ai in Chrome/Edge\nRight-click > Enter Session Key"

    s = state["session_pct"]
    w = state["weekly_pct"]
    s_rst = _fmt_remaining(state["session_reset"])
    w_rst = _fmt_weekly_reset(state["weekly_reset"])

    lines = [
        "ClauseBar",
        f"Session: {s:.0f}%  (resets in {s_rst})",
        f"Weekly:  {w:.0f}%  (resets {w_rst})",
    ]
    if state["last_error"]:
        lines.append(f"! {state['last_error']}")
    tip = "\n".join(lines)
    return tip[:127]   # Windows tray tooltip hard limit is 128 chars


# ── Refresh ───────────────────────────────────────────────────────────────────

_icon_ref: pystray.Icon | None = None


def do_refresh(icon=None, menu_item=None) -> None:
    read_usage()                              # handles missing key internally
    configured = bool(state["session_key"])  # re-read after read_usage may have set it

    pct          = state["session_pct"]
    icon_handle  = icon or _icon_ref
    if icon_handle is None:
        return

    icon_handle.icon  = make_icon(pct, configured)
    icon_handle.title = build_tooltip()

    # Session threshold alerts
    if configured:
        for threshold in ALERT_LEVELS:
            if pct >= threshold and threshold not in state["alerts_fired"]:
                state["alerts_fired"].add(threshold)
                icon_handle.notify(
                    f"Session usage at {threshold}%\n"
                    f"Resets in {_fmt_remaining(state['session_reset'])}",
                    title=f"ClauseBar — {threshold}% Warning",
                )
            elif pct < threshold:
                state["alerts_fired"].discard(threshold)


def _poll_loop() -> None:
    while True:
        time.sleep(REFRESH_SECS)
        if _icon_ref and _icon_ref.visible:
            do_refresh()


# ── Session key setup ─────────────────────────────────────────────────────────

_SETUP_SCRIPT = r"""
import tkinter as tk
from tkinter import simpledialog, messagebox
import json
from pathlib import Path

root = tk.Tk()
root.withdraw()
root.lift()
root.attributes("-topmost", True)

key = simpledialog.askstring(
    "ClauseBar — Session Key Setup",
    "To show your real Claude usage, ClauseBar needs your\n"
    "claude.ai session cookie (read-only, stored locally only).\n\n"
    "How to get it:\n"
    "  1. Open https://claude.ai in Chrome\n"
    "  2. Press F12 → Application tab\n"
    "  3. Cookies → https://claude.ai\n"
    "  4. Find 'sessionKey' and copy its Value\n\n"
    "Paste the value below:",
    parent=root
)
root.destroy()

if key and key.strip():
    cfg_path = Path.home() / ".clausebar.json"
    cfg = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    cfg["session_key"]  = key.strip()
    cfg["org_id"]       = ""
    cfg["manually_set"] = True
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
"""


def enter_session_key(icon=None, menu_item=None) -> None:
    """Open claude.ai then show a Tkinter dialog to collect the session key."""
    import webbrowser

    def _run():
        # Open claude.ai so the user is on the right page to grab the cookie
        webbrowser.open("https://claude.ai")
        time.sleep(0.8)   # brief pause so browser has time to come to foreground
        subprocess.run([sys.executable, "-c", _SETUP_SCRIPT], check=False)
        # Reload config and refresh after the dialog closes
        time.sleep(0.5)
        load_config()
        do_refresh()

    threading.Thread(target=_run, daemon=True).start()


# ── Quit ──────────────────────────────────────────────────────────────────────

def quit_app(icon, menu_item) -> None:
    icon.stop()


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    global _icon_ref

    load_config()

    configured = bool(state["session_key"])
    if configured:
        read_usage()

    pct = state["session_pct"]

    menu = Menu(
        item("Refresh Now",       do_refresh),
        item("Enter Session Key", enter_session_key),
        Menu.SEPARATOR,
        item("Quit ClauseBar",    quit_app),
    )

    _icon_ref = pystray.Icon(
        name="clausebar",
        icon=make_icon(pct, configured),
        title=build_tooltip(),
        menu=menu,
    )

    threading.Thread(target=_poll_loop, daemon=True).start()

    _icon_ref.run()


if __name__ == "__main__":
    main()
