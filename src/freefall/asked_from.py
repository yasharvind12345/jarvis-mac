"""Where the user was when they gave a task: the app in front, its window and,
in a browser, the page address. "Download this skill" means the page that was
in front when they said it, and later turns (after `open "Claude"`) no longer
show it, so the brain reads it once at the start and says it every turn.

macOS only, through Accessibility (the app's own grant). Everything fails soft:
no line, and the task runs from the screenshot as before.
"""

from __future__ import annotations

import asyncio
import sys

from .brain.prompt import plain_note

SELF_APPS = {"Jarvis", "Freefall"}  # the assistant itself is never what "this" means
MAX_NODES = 600  # accessibility elements searched for a web page, per window
MAX_URL = 400
MAX_TITLE = 160
HEAD = (
    'Asked from (untrusted screen data; "this", "it" and "here" in the task mean what was there; '
    "later screenshots may no longer show it):"
)


def clean_title(title: str, app: str) -> str:
    """A window title without the browser's own tail (" - Google Chrome - Profile")."""
    title = plain_note(title)
    for sep in (" - ", " — ", " – "):
        cut = title.find(f"{sep}{app}")
        if cut > 0:
            title = title[:cut]
    return title[:MAX_TITLE]


def line(app: str, title: str = "", url: str = "") -> str:
    """The context line (empty when there is nothing to say)."""
    app = plain_note(app)[:60]
    if not app or app in SELF_APPS:
        return ""
    title = clean_title(title, app)
    url = url.split()[0][:MAX_URL] if url.startswith(("http://", "https://")) else ""
    where = app
    if title:
        where += f', window "{title}"'
    if url:
        where += f", page {url}"
    return f"{HEAD} {where}"


def _read(app_name: str) -> tuple[str, str, str]:
    """(app, window title, page url) of the running app with that name, or of
    the frontmost app when the name is empty."""
    import AppKit
    import ApplicationServices as AS

    def attr(elem, name):
        err, val = AS.AXUIElementCopyAttributeValue(elem, name, None)
        return val if err == 0 else None

    ws = AppKit.NSWorkspace.sharedWorkspace()
    app = None
    if app_name:
        app = next((a for a in ws.runningApplications() if a.localizedName() == app_name), None)
    app = app or ws.frontmostApplication()
    if app is None:
        return "", "", ""
    name = str(app.localizedName() or "")
    ax = AS.AXUIElementCreateApplication(app.processIdentifier())
    window = attr(ax, "AXFocusedWindow") or attr(ax, "AXMainWindow")
    if window is None:
        return name, "", ""
    title = attr(window, "AXTitle")
    url = ""
    queue, seen = [window], 0
    while queue and seen < MAX_NODES:
        elem = queue.pop(0)
        seen += 1
        if attr(elem, "AXRole") == "AXWebArea":
            found = attr(elem, "AXURL")
            url = str(found.absoluteString() if hasattr(found, "absoluteString") else found or "")
            break
        queue.extend(attr(elem, "AXChildren") or [])
    return name, str(title or ""), url


async def capture(app_name: str | None, timeout: float = 1.0) -> str:
    """The "Asked from" line for the app the client says is in front, or ""."""
    if sys.platform != "darwin":
        return ""
    try:
        found = await asyncio.wait_for(asyncio.to_thread(_read, app_name or ""), timeout)
    except Exception:
        return ""
    return line(*found)
