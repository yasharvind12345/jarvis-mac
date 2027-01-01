"""macOS permission and password prompts, which only the user may answer.

Jarvis once clicked "Allow" on a "would like to access files" prompt a dozen
times. macOS ignores posted clicks there, but that must not be the only thing
in the way: while such a prompt is up, no input is sent at all."""

from __future__ import annotations

import sys

# Processes that show nothing but system prompts: permissions (TCC), passwords,
# Touch ID, the Accessibility request, and "downloaded from the internet, open it?".
PROMPT_OWNERS = {
    "UserNotificationCenter",
    "SecurityAgent",
    "coreautha",
    "universalAccessAuthWarn",
    "CoreServicesUIAgent",
}
MESSAGE = "macOS is asking you for permission. I never answer those: please answer it, then ask me again"


def blocking(windows: list[dict]) -> bool:
    """`windows` front to back, as CGWindowListCopyWindowInfo gives them. A prompt
    blocks when it floats above the apps, or is the front window; one left behind
    other windows (they stay around for days) does not."""
    front = True
    for w in windows:
        layer, owner = w.get("kCGWindowLayer", 0), w.get("kCGWindowOwnerName", "")
        if owner in PROMPT_OWNERS and (layer > 0 or front):
            return True
        if layer == 0:
            front = False
    return False


def prompt_up() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz
    except ImportError:
        return False
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    return blocking([dict(w) for w in Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []])


def title_of(windows: list[dict]) -> str:
    """The title of the front ordinary window (a browser's is its tab's), "" when unknown.
    Untitled ones of the same app are passed over: Chrome's card over a tab under the
    pointer is one, and it hid the title of the tab that was to stay open."""
    ordinary = [w for w in windows if w.get("kCGWindowLayer", 0) == 0]
    app = ordinary[0].get("kCGWindowOwnerPID") if ordinary else None
    return next((str(w["kCGWindowName"])[:200] for w in ordinary if w.get("kCGWindowOwnerPID") == app and w.get("kCGWindowName")), "")


def app_windows() -> list[tuple[str, int]]:
    """(app, window number) of the ordinary windows, front to back; [] when unknown."""
    if sys.platform != "darwin":
        return []
    try:
        import Quartz
    except ImportError:
        return []
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    found = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []
    return [(str(w.get("kCGWindowOwnerName") or ""), int(w["kCGWindowNumber"])) for w in found if w.get("kCGWindowLayer", 0) == 0]


def front_title() -> str:
    if sys.platform != "darwin":
        return ""
    try:
        import Quartz
    except ImportError:
        return ""
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    return title_of([dict(w) for w in Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []])


def screen_locked() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz
    except ImportError:
        return False
    return bool((Quartz.CGSessionCopyCurrentDictionary() or {}).get("CGSSessionScreenIsLocked"))
