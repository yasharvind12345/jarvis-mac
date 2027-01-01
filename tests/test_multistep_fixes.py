"""Local patches: hover-reveal clicks, tool-call markup, refused-step feedback."""

from types import SimpleNamespace

from freefall.commands import parse_all
from freefall.server.dispatch import stale


def frame(seq, t, jpeg):
    return SimpleNamespace(seq=seq, t=t, width=100, height=100, jpeg=jpeg, meta={"display": 0})


def test_inspect_and_move_are_never_stale():
    old, new = frame(1, 0.0, b"a"), frame(2, 5.0, b"b")
    for line in ("inspect 10 10 20 20", "move 50 50"):
        (cmd,) = parse_all(line, width=100, height=100)
        assert stale(cmd, old, new, 10.0) is False


def test_tool_call_markup_becomes_commands():
    cmds = parse_all(
        '<parameter name="click">60 45</parameter>\n<parameter name="say">Chat is open.</parameter>',
        width=100,
        height=100,
    )
    assert [c.raw for c in cmds] == ["click 60 45", 'say "Chat is open."']


def test_natural_spellings_of_clicks():
    cmds = parse_all("right-click 82 27\ndouble-click 10 10\nhover 5 6\nright click 1 2", width=100, height=100)
    assert [c.raw for c in cmds] == ["click 82 27 right", "double 10 10", "move 5 6", "click 1 2 right"]


def test_tagged_alias():
    (cmd,) = parse_all('<parameter name="right-click">82 27</parameter>', width=100, height=100)
    assert cmd.raw == "click 82 27 right"


def _jpeg(*shapes, quality=70):
    from io import BytesIO

    from PIL import Image, ImageDraw

    im = Image.new("RGB", (100, 100), "white")
    d = ImageDraw.Draw(im)
    d.text((40, 45), "Tomorrow", fill="black")
    for box, fill in shapes:
        d.rectangle(box, fill=fill)
    out = BytesIO()
    im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def test_noise_near_the_target_is_not_a_changed_screen():
    """58 of 165 logged clicks were refused: a blinking cursor or JPEG noise counted as a new screen."""
    old = frame(1, 0.0, _jpeg())
    (click,) = parse_all("click 50 50", width=100, height=100)
    (drag,) = parse_all("drag 10 10 50 50", width=100, height=100)
    cursor = frame(2, 5.0, _jpeg(((61, 42, 61, 58), "black"), quality=60))  # just outside the spot
    assert stale(click, old, cursor, 5.0) is False
    # Another label, another colour, or a drag's far end replaced: still refused.
    for other in (_jpeg(((38, 42, 90, 58), "white")), _jpeg(((30, 30, 70, 70), "#e0ffff"))):
        assert stale(click, old, frame(2, 5.0, other), 5.0) is True
        assert stale(drag, old, frame(2, 5.0, other), 5.0) is True


def test_a_wrong_folder_path_is_recoverable_and_names_the_right_one(tmp_path, monkeypatch):
    from freefall.server import dispatch
    from freefall.server.dispatch import find_folder, recoverable

    hits = "\n".join(f"{tmp_path}/{p}" for p in ("Library/Taxes", "Documents/Old/Taxes", "Documents/Taxes", ".hidden/Taxes"))
    asked = []

    def spotlight(argv, **kw):
        asked.append(argv[-1])
        return SimpleNamespace(stdout=hits if "taxes" in argv[-1] else "")

    monkeypatch.setattr(dispatch.subprocess, "run", spotlight)
    monkeypatch.setattr(dispatch.sys, "platform", "darwin")

    (tmp_path / "JarvisLab").mkdir()
    assert find_folder("~/Desktop/JarvisLab", tmp_path) == ["~/JarvisLab"]
    assert find_folder("taxes", tmp_path) == ["~/Documents/Taxes", "~/Documents/Old/Taxes"]
    assert find_folder("nope", tmp_path) == [] == find_folder("/", tmp_path)
    assert find_folder('x" || kMDItemFSName == "*', tmp_path) == [] and len(asked) == 2  # never part of the query
    assert recoverable("open_not_found", "drive") and recoverable("post_failed", "drive") is None
