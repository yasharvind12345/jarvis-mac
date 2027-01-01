"""`system` lines: volume, mute and dark mode set by the brain, never by
hunting through System Settings; the battery level is in the context.

The planner took many turns (and often failed) to slide the volume or find
Appearance in System Settings. Dry-run and Guide must never change the Mac.
No real AppleScript runs here: macsystem.run is replaced.
"""

import asyncio

import pytest

from freefall.act import macsystem
from freefall.brain.prompt import system_prompt
from freefall.commands import GUIDE_VERBS, MUTATING, Command, parse_line
from brain_host import as_brain_host
from test_background_recovery import planner
from test_server import ack, client, send, until


def test_system_grammar():
    assert parse_line("system volume 30").args == {"action": "volume", "level": 30}
    assert parse_line("system volume 0%").args == {"action": "volume", "level": 0}
    assert parse_line("system mute").args == {"action": "mute"}
    assert parse_line("system unmute").args == {"action": "unmute"}
    assert parse_line("system dark off").args == {"action": "dark", "on": False}
    for bad in ("system volume 101", "system volume loud", "system dark", "system reboot", "system mute now"):
        assert not isinstance(parse_line(bad), Command), bad
    assert parse_line("System Settings is open") is None  # prose
    assert "system" in MUTATING and "system" not in GUIDE_VERBS


def test_system_scripts():
    assert macsystem.script({"action": "volume", "level": 30}) == [
        "set volume output volume 30",
        "set volume without output muted",
    ]
    assert macsystem.script({"action": "volume", "level": 0}) == ["set volume output volume 0"]
    assert macsystem.script({"action": "mute"}) == ["set volume with output muted"]
    assert macsystem.script({"action": "dark", "on": True})[0].endswith("set dark mode to true")


def test_battery_line():
    out = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t79%; charging; 0:42 remaining present: true\n"
    assert macsystem.parse_battery(out) == "Battery: 79%, charging"
    assert macsystem.parse_battery("Now drawing from 'AC Power'\n") is None  # a Mac without a battery


def test_only_the_app_client_on_macos_lists_it():
    assert "system volume N" in system_prompt(platform="macos", app_client=True)
    assert "system volume N" not in system_prompt(platform="macos")
    assert "system volume N" not in system_prompt(platform="windows", app_client=True)


@pytest.mark.parametrize("mode,changes", [("drive", True), ("background", True), ("dry-run", False)])
def test_system_runs_in_the_brain_and_never_in_dry_run(monkeypatch, mode, changes):
    as_brain_host(monkeypatch, "macos")
    ran, seen = [], []

    async def fake_run(args, timeout=15.0):
        ran.append(args)
        return None

    monkeypatch.setattr(macsystem, "run", fake_run)
    planner(monkeypatch, [["system volume 30", 'done "volume 30"']], seen)

    async def run():
        async with client(mode, platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="set the volume to 30 percent")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            # The app never gets the system line, only what comes after it.
            assert c["line"] == 'done "volume 30"'
            await ack(ws, c)
            await until(ws, "task.updated")

    asyncio.run(run())
    assert ran == ([{"action": "volume", "level": 30}] if changes else [])


def test_an_automation_refusal_reaches_the_planner(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []

    async def refused(args, timeout=15.0):
        return "system_not_allowed: the user must allow Jarvis to control System Events"

    monkeypatch.setattr(macsystem, "run", refused)
    planner(monkeypatch, [["system dark on"], ['say "Please allow Jarvis in Automation settings."', 'done "asked"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="turn on dark mode")
            await until(ws, "say")

    asyncio.run(run())
    # Nothing was typed or clicked, so the task goes on and the planner hears why.
    assert "the user must allow Jarvis to control System Events" in seen[1][1]


def test_an_ignored_change_is_an_error_not_a_success():
    # AirPods Max accept a new volume and stay where they were.
    now = "output volume:50, input volume:31, alert volume:100, output muted:false"
    assert "still 50" in macsystem.no_effect({"action": "volume", "level": 30}, now)
    assert macsystem.no_effect({"action": "volume", "level": 51}, now) is None  # outputs round
    assert "ignored mute" in macsystem.no_effect({"action": "mute"}, now)
    assert macsystem.no_effect({"action": "unmute"}, now) is None
    assert "no volume setting" in macsystem.no_effect({"action": "volume", "level": 30}, "output volume:missing value")


def test_the_done_check_reads_the_real_volume_only_after_a_system_line(monkeypatch):
    """The screenshot does not show the volume, so "volume 30" was judged not
    done and set again until the time limit."""
    from test_brain import make

    async def state():
        return "output volume 30 of 100, not muted"

    monkeypatch.setattr(macsystem, "state", state)
    brain, *_ = make(['done "ok"\n'])
    assert asyncio.run(brain._system_state()) == ""  # no system line ran
    brain._used_system, brain.cfg.dry_run = True, False
    assert "output volume 30 of 100" in asyncio.run(brain._system_state())


def test_remind_grammar():
    import datetime as dt

    got = parse_line('system remind "Pay rent" at 2026-12-31 18:30').args
    assert got == {"action": "remind", "title": "Pay rent", "due": dt.datetime(2026, 12, 31, 18, 30)}
    assert parse_line('system remind "Buy milk, eggs"').args["due"] is None
    assert parse_line('system remind "Gym" on 2026-12-28').args["due"].hour == 9
    for bad in ('system remind ""', 'system remind "x" at tomorrow', 'system remind "x" at 2026-02-30 09:00', "system remind x"):
        assert not isinstance(parse_line(bad), Command), bad


def test_a_reminder_title_is_an_argument_never_script(monkeypatch):
    calls = []

    async def fake(lines, timeout, argv_tail=None):
        calls.append((lines, argv_tail))
        return argv_tail[0], None

    monkeypatch.setattr(macsystem, "_osascript", fake)
    monkeypatch.setattr(macsystem.sys, "platform", "darwin")
    title = 'x" & (do shell script "id") & "'
    assert asyncio.run(macsystem.run({"action": "remind", "title": title, "due": None})) is None
    assert calls[0][1] == [title] and title not in calls[0][0][0]


def test_text_files_and_folders_are_made_directly(tmp_path):
    def do(line):
        cmd = parse_line(line)
        return macsystem.make_file(cmd.args, tmp_path)

    (tmp_path / "Lab").mkdir()
    assert do(r'system write "~/Lab/Trip/packing.txt" "Socks\n\"Big\" hat"') is None  # makes Trip too
    assert (tmp_path / "Lab/Trip/packing.txt").read_text() == 'Socks\n"Big" hat\n'
    assert "already there" in do('system write "~/Lab/Trip/packing.txt" "x"')  # never replaces
    assert "Socks" in (tmp_path / "Lab/Trip/packing.txt").read_text()
    assert do('system folder "~/Lab/Week 1"') is None and (tmp_path / "Lab/Week 1").is_dir()
    assert do('system folder "~/Lab/Week 1"') is None  # already there: what was asked for
    assert do('system folder "~/Lab/Course/Week 1"') is None and (tmp_path / "Lab/Course/Week 1").is_dir()
    assert "already there" in do('system folder "~/Lab/Trip/packing.txt"')
    assert "no folder" in do('system write "~/Desktop/Lab/Trip/a.txt" "x"')  # a wrong path makes nothing
    assert not (tmp_path / "Desktop").exists()


@pytest.mark.parametrize(
    "path", ["~/.zshrc.txt", "~/.ssh/x.txt", "~/Library/a.txt", "~/Lab/run.sh", "~/Lab/a.command", "/etc/a.txt", "~/../a.txt", "Lab/a.txt", "~/out/a.txt"]
)
def test_files_stay_visible_text_inside_the_home_folder(tmp_path, path):
    home = tmp_path / "home"
    for d in ("Lab", ".ssh", "Library"):
        (home / d).mkdir(parents=True)
    (home / "out").symlink_to(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    assert macsystem.make_file({"action": "write", "path": path, "text": "x"}, home).startswith("system_bad_path")
    assert sorted(tmp_path.rglob("*")) == before


def test_file_lines_that_do_not_parse():
    for bad in ('system write "~/a.txt"', "system folder", 'system write "~/a.txt" "x" "y"', 'system write "~/a.txt" ""'):
        assert not isinstance(parse_line(bad), Command), bad


def test_prose_that_starts_with_open_is_not_a_command():
    assert parse_line("open the Wikipedia pages: I'll open new tabs with the article URLs.") is None
    assert parse_line("open Visual Studio Code").args == {"text": "Visual Studio Code"}


def test_a_bare_shortcut_is_a_press():
    assert parse_line("cmd+n") == parse_line("press cmd+n")
    assert parse_line("cmd+shift+3").verb == "press"
    for prose in ("cmd+n opens a window", "cmd", "+n", "ctrl and c"):
        assert parse_line(prose) is None


def test_files_move_into_a_folder_and_replace_nothing(tmp_path):
    def do(line):
        return macsystem.move_file(parse_line(line).args, tmp_path)

    for d in ("Lab/Archive", "Library", ".ssh", "Documents"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "Documents/.localized").touch()
    (tmp_path / "Lab/report.txt").write_text("new")
    assert "there is report.txt" in do('system move "~/Lab/report" "~/Lab/Archive"')
    assert "no folder" in do('system move "~/Lab/report.txt" "~/Lab/Archve"')
    assert do('system move "~/Lab/report.txt" "~/Lab/Archive"') is None
    assert (tmp_path / "Lab/Archive/report.txt").read_text() == "new" and not (tmp_path / "Lab/report.txt").exists()
    (tmp_path / "Lab/report.txt").write_text("newer")
    assert "already has a report.txt" in do('system move "~/Lab/report.txt" "~/Lab/Archive"')
    assert (tmp_path / "Lab/Archive/report.txt").read_text() == "new" and (tmp_path / "Lab/report.txt").exists()
    assert do('system move "~/Lab" "~/Lab/Archive"').startswith("system_failed")  # into itself
    for bad in (
        '"~/Lab/report.txt" "~/Library"', '"~/Lab/report.txt" "~/.ssh"', '"~/Lab/report.txt" "/tmp"', '"/etc/hosts" "~/Lab"',
        '"~/Lab/../.ssh" "~/Lab"', '"~/Documents" "~/Lab"', '"Lab/report.txt" "~/Lab/Archive"',
    ):
        assert do("system move " + bad).startswith("system_bad_path"), bad
    assert (tmp_path / "Lab/report.txt").exists() and (tmp_path / "Documents").exists()


def test_zip_lands_next_to_the_folder_and_replaces_nothing(tmp_path):
    import zipfile

    def do(line):
        return macsystem.zip_file(parse_line(line).args, tmp_path)

    for d in ("Lab/Photos", "Library", ".ssh"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "Lab/Photos/a.png").write_bytes(b"a")
    assert do('system zip "~/Lab/Photos"') is None
    made = tmp_path / "Lab/Photos.zip"
    assert "Photos/a.png" in zipfile.ZipFile(made).namelist() and (tmp_path / "Lab/Photos/a.png").exists()
    before = made.read_bytes()
    assert "already a Photos.zip" in do('system zip "~/Lab/Photos"') and made.read_bytes() == before
    assert "no ~/Lab/Fotos" in do('system zip "~/Lab/Fotos"')
    for bad in ("~/Library", "~/.ssh", "/etc/hosts", "Lab/Photos", "~/Lab/../.ssh", "~"):
        assert do(f'system zip "{bad}"').startswith("system_bad_path"), bad
    assert sorted(p.name for p in (tmp_path / "Lab").iterdir()) == ["Photos", "Photos.zip"]  # nothing half made


def test_run_zips_and_moves(tmp_path, monkeypatch):
    monkeypatch.setattr(macsystem.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(macsystem.sys, "platform", "darwin")
    (tmp_path / "Lab/Old").mkdir(parents=True)
    (tmp_path / "Lab/a.txt").write_text("a")
    assert asyncio.run(macsystem.run(parse_line('system zip "~/Lab/a.txt"').args)) is None
    assert asyncio.run(macsystem.run(parse_line('system move "~/Lab/a.txt.zip" "~/Lab/Old"').args)) is None
    assert (tmp_path / "Lab/Old/a.txt.zip").exists()


def test_a_missing_folder_is_not_made_when_it_is_somewhere_else(tmp_path):
    def do(line):
        return macsystem.make_file(parse_line(line).args, tmp_path)

    for d in ("Lab", "Desktop"):
        (tmp_path / d).mkdir()
    assert do('system folder "~/Desktop/Lab/Projects"').endswith("there is ~/Lab")
    assert do('system write "~/Desktop/Lab/a.txt" "a"').endswith("there is ~/Lab") and not (tmp_path / "Desktop/Lab").exists()
    assert do('system folder "~/Lab/Projects"') is None and (tmp_path / "Lab/Projects").is_dir()
    assert do('system folder "~/Desktop/Trip/Rome"') is None  # a new place is still made
    assert do('system folder "~/Desktop/Lab"') is None  # and the same name, when it is asked for itself
