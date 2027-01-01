import asyncio

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig, timing_table
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame
from brain_host import as_brain_host

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def make(script, decider=None, delay=0.0, **cfg):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=delay)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, platform=cfg.get("platform")),  # the brain's platform, if the test names one
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 3, **cfg}),
        printer=lambda msg: None,
    )
    return brain, provider, backend, decider


def test_commands_dispatch_while_model_is_still_streaming():
    script = "click 10 10\n" + "x" * 200 + '\ndone "ok"\n'
    brain, provider, backend, _ = make(script, delay=0.005)
    result = asyncio.run(brain.run("test"))
    assert result.status == "done"
    first = result.timings[0]
    # The click was dispatched long before the provider finished streaming.
    assert first.dispatched_t is not None
    assert provider.timing.done_at is not None
    assert brain.clock.from_mono(provider.timing.done_at) - first.dispatched_t > 0.1
    assert [e.kind for e in backend.posted][:3] == ["mouse_move", "mouse_down", "mouse_up"]


def test_lines_after_done_never_run():
    brain, provider, backend, _ = make('click 10 10\ndone "ok"\nclick 20 20\ntype "late"\n')
    result = asyncio.run(brain.run("test"))
    assert result.status == "done" and result.commands == 2
    assert [t.command for t in result.timings] == ["click 10 10", 'done "ok"']
    assert [e.kind for e in backend.posted].count("mouse_down") == 1
    assert not any(e.kind == "unicode" for e in backend.posted)


def test_cancelled_run_releases_held_input():
    brain, provider, backend, _ = make("hold shift\n" + "x" * 2000 + "\n", delay=0.01)

    async def go():
        task = asyncio.create_task(brain.run("t"))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if brain.executor.held.keys:
                break
        assert brain.executor.held.keys == ["shift"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert brain.executor.held.keys == []
    assert [(e.kind, e.key) for e in backend.posted][-1] == ("key_up", "shift")


def test_context_carries_held_modifiers_and_confirmed_commands():
    scripts = ["hold shift\nclick 5 5\n", 'release shift\ndone "ok"\n']
    brain, provider, backend, _ = make(scripts)
    result = asyncio.run(brain.run("select things"))
    assert result.status == "done" and result.turns == 2
    second_ctx = provider.calls[1]["messages"][1].content
    assert "Held modifiers: shift" in second_ctx
    # Held keys no longer need a confirmation: only sends, deletes, payments, credentials do.
    assert "click 5 5 (ok, simulated" in second_ctx and "would ask user" not in second_ctx
    assert "Mode: dry-run" in second_ctx
    assert brain.executor.held.describe() == "none"


def test_rejected_lines_feed_back_and_risky_commands_are_flagged():
    scripts = ["click 99999 1\n", 'type "pay now"\ndone "x"\n']
    decider = FakeDecider({"risk": 4})
    brain, provider, backend, _ = make(scripts, decider=decider)
    result = asyncio.run(brain.run("t"))
    ctx2 = provider.calls[1]["messages"][1].content
    assert "rejected 'click 99999 1'" in ctx2
    typed = [t for t in result.timings if t.command.startswith("type")][0]
    assert typed.extra["verdict"] == "confirm" and typed.extra["risk"] == 1.0
    assert "risk" in decider.calls[0]["questions"]


def test_live_mode_denies_unconfirmed_risky_action():
    brain, provider, backend, _ = make(['type "delete everything"\ndone "x"\n'], decider=FakeDecider({"risk": 4}))
    brain.cfg.dry_run = False
    brain.gate.live = True  # no confirm callback -> deny
    result = asyncio.run(brain.run("t"))
    assert backend.posted == []
    assert result.timings[0].extra["verdict"] == "deny"


def test_kill_switch_stops_run():
    brain, provider, backend, _ = make(["click 1 1\n" * 50], delay=0.01)

    async def go():
        async def kill():
            await asyncio.sleep(0.05)
            brain.killswitch.trigger("test")

        asyncio.create_task(kill())
        return await brain.run("t")

    result = asyncio.run(go())
    assert result.status == "stopped"
    assert len(result.timings) < 50


def test_step_done_verification_and_timing_table():
    brain, provider, backend, decider = make(['done "finished"\n'])
    result = asyncio.run(brain.run("t"))
    assert result.summary == "finished"
    assert any("step_done" in c["questions"] for c in decider.calls)
    table = timing_table(result.timings)
    assert "obs" in table and "done" in table


def test_no_commands_produces_feedback():
    brain, provider, backend, _ = make(["I think I should click.\n", 'done "ok"\n'])
    asyncio.run(brain.run("t"))
    assert "no valid command lines" in provider.calls[1]["messages"][1].content


def test_note_and_task_commands_update_store():
    brain, provider, backend, _ = make(['note "the button is blue"\ntask add "second job"\ndone "ok"\n'])
    asyncio.run(brain.run("first job"))
    titles = [t.title for t in brain.tasks.list()]
    assert titles == ["first job", "second job"]
    assert brain.tasks.notes() == ["the button is blue"]


def test_done_with_low_step_done_is_unverified_in_dry_run():
    brain, provider, backend, _ = make(['done "searched"\n'], decider=FakeDecider({"risk": 0, "step_done": 0.0}))
    result = asyncio.run(brain.run("t"))
    assert result.status == "unverified" and result.verified_p == 0.0
    assert "step_done p=0.00" in result.error and "dry-run" in result.error
    assert len(provider.calls) == 1


def clicks(backend):
    return [e for e in backend.posted if e.kind == "mouse_down"]


def test_early_step_done_ends_task_before_the_next_turn_acts():
    # The model would click again; step_done already sees the task complete.
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.9}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.verified_p == 0.9 and result.turns == 1
    assert "step_done" in result.summary
    # The second turn streamed (overlapped) but its click was held, then dropped.
    assert len(provider.calls) == 2
    assert len(clicks(backend)) == 1
    assert [t.command for t in result.timings] == ["click 10 10"]


def test_early_step_done_below_threshold_lets_the_turn_act():
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.6}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.turns == 2 and result.summary == "x"
    assert len(clicks(backend)) == 2


def test_early_step_done_is_off_in_dry_run_and_when_disabled():
    scripts = ["click 10 10\n", 'done "x"\n']
    for dry, thr in ((True, 0.8), (False, None)):
        brain, provider, backend, decider = make(scripts, app_response_timeout_s=0.05, early_done_threshold=thr)
        brain.cfg.dry_run = dry
        result = asyncio.run(brain.run("t"))
        assert result.turns == 2 and result.summary == "x"


def test_small_changes_never_trigger_needs_replan():
    brain, *_ = make(['done "x"\n'])
    f = Frame(b"", 1000, 500, 0.0)
    f.meta["changed_rect"] = []
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 50, 50]
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 400, 300]
    assert not brain._small_change(f)
    del f.meta["changed_rect"]
    assert not brain._small_change(f)


def test_a_new_window_is_never_a_small_change():
    brain, *_ = make(['done "x"\n'])
    base = Frame(b"", 1000, 500, 0.0)
    base.meta["windows"] = 1
    f = Frame(b"", 1000, 500, 1.0)
    f.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert brain._small_change(f, base)
    f.meta["windows"] = 2  # a small dialog opened
    assert not brain._small_change(f, base)
    g = Frame(b"", 1000, 560, 1.0)  # the captured area grew
    g.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert not brain._small_change(g, base)


def test_done_with_low_step_done_keeps_going_in_live_mode():
    scripts = ['done "too early"\n', 'done "really done"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=2)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert len(provider.calls) == 2
    assert "not done yet" in provider.calls[1]["messages"][1].content
    assert result.status == "unverified" and "no turns left" in result.error


def test_step_done_timeout_does_not_report_success_or_repeat_an_action():
    class TimeoutDecider(FakeDecider):
        async def decide(self, questions, **kwargs):
            if questions[0].name == "step_done":
                raise TimeoutError("offline test")
            return await super().decide(questions, **kwargs)

    brain, provider, backend, _ = make(
        'click 10 10\ndone "selected"\n',
        decider=TimeoutDecider({"risk": 0}),
        dry_run=False,
        app_response_timeout_s=0.01,
    )
    result = asyncio.run(brain.run("select the row"))
    assert result.status == "unverified" and result.verified_p is None
    assert result.summary == "selected" and "step_done" in result.error
    assert len(provider.calls) == 1 and len(clicks(backend)) == 1


def test_missing_step_done_probability_is_unverified():
    from freefall.decide.base import Answer

    class NoProbability(FakeDecider):
        async def decide(self, questions, **kwargs):
            return [Answer("step_done", "predicate")]

    brain, *_ = make('done "ready"\n', decider=NoProbability(), dry_run=False)
    result = asyncio.run(brain.run("check the label"))
    assert result.status == "unverified" and result.verified_p is None


def test_missing_verifier_preserves_dry_run_and_explicit_opt_out():
    for options in ({"dry_run": True}, {"dry_run": False, "verify_done": False}):
        brain, *_ = make('done "ready"\n', **options)
        brain.decider = None
        result = asyncio.run(brain.run("check the label"))
        assert result.status == "done" and result.verified_p is None


def test_a_question_to_the_user_ends_the_run_instead_of_asking_again():
    """#94: the prompt says "If you need the user, use say". A turn that only
    asks must hand over to the user, not start another turn on the same
    screen and ask the same question again until max_turns."""
    question = 'say "Should I search YouTube or Google?"\n'
    brain, provider, backend, _ = make(question, max_turns=6, dry_run=False, app_response_timeout_s=0.01)
    result = asyncio.run(brain.run("search for news"))
    assert result.status == "asked" and result.turns == 1
    assert result.summary == "Should I search YouTube or Google?"
    assert len(provider.calls) == 1


def test_saying_while_acting_or_waiting_is_not_a_question():
    # Narration with an action, or with a wait for the page, keeps the run going.
    for turn in ('say "Opening Chrome"\npress cmd+space\n', 'say "Waiting for the page"\nwait 100\n'):
        brain, provider, _, _ = make(
            [turn, 'done "ok"\n'], dry_run=False, app_response_timeout_s=0.01, early_done_threshold=None
        )
        result = asyncio.run(brain.run("open chrome"))
        assert result.status == "done" and result.turns == 2, turn


def test_saying_while_drawing_is_not_a_question():
    # A say with a drawing shows the user something; the run keeps going.
    brain, provider, _, _ = make(
        ['circle 40 18 12\nsay "This is the button"\n', 'done "ok"\n'],
        dry_run=False,
        app_response_timeout_s=0.01,
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("show me the button"))
    assert result.status == "done" and result.turns == 2


def test_a_question_after_some_work_still_hands_over():
    scripts = ["click 10 10\n", 'note "two results"\nsay "Which of the two results do you want?"\n']
    brain, provider, _, _ = make(
        scripts,
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
        max_turns=6,
        dry_run=False,
        app_response_timeout_s=0.01,
    )
    result = asyncio.run(brain.run("open the result"))
    assert result.status == "asked" and result.turns == 2 and len(provider.calls) == 2


def _live(script, decider=None, **cfg):
    return make(
        script,
        decider=decider or FakeDecider({"risk": 0, "step_done": 0.1}),
        dry_run=False,
        app_response_timeout_s=0.01,
        **{"max_turns": 6, **cfg},
    )


def _clicks(backend):
    return sum(e.kind == "mouse_down" for e in backend.posted)


def test_the_same_actions_three_turns_running_stop_the_run():
    """#95: a click that does nothing used to be posted every turn until max_turns."""
    brain, provider, backend, _ = _live("click 746 519\n")
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "stuck" and result.turns == 3
    assert len(provider.calls) == 3 and _clicks(backend) == 2  # the third copy never ran
    assert "click 746 519" in result.error
    # The model was told before its third turn.
    assert "exactly the same actions as last turn: click 746 519" in provider.calls[2]["messages"][1].content


def test_doing_something_different_after_the_warning_continues():
    scripts = ["click 746 519\n", "click 746 519\n", "click 100 200\n", 'done "opened"\n']
    brain, provider, backend, _ = _live(
        scripts, decider=FakeDecider({"risk": 0, "step_done": 0.9}), early_done_threshold=None
    )
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "done" and result.turns == 4 and _clicks(backend) == 3


def test_a_repeated_line_is_skipped_but_the_rest_of_the_turn_runs():
    scripts = ["click 746 519\n", "click 746 519\n", 'click 746 519\ntype "cats"\n', 'done "searched"\n']
    brain, provider, backend, _ = _live(
        scripts, decider=FakeDecider({"risk": 0, "step_done": 0.9}), early_done_threshold=None
    )
    result = asyncio.run(brain.run("search cats"))
    assert result.status == "done" and _clicks(backend) == 2
    assert any(e.kind == "unicode" for e in backend.posted)
    assert "click 746 519 (skipped: the same action already ran" in provider.calls[3]["messages"][1].content


def _screen_moves_after_each_action(brain):
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        # The screen moved: a new, changed frame arrives after each action. It
        # reuses the last frame's time, as a coarse clock (Windows) can: the
        # guard must not depend on timestamps to see the change.
        brain.ring.push(
            Frame(b"\xff\xd8moved" + bytes([brain.ring.seq]), 1280, 831, brain.ring.newest().t, display=DISPLAY)
        )
        return res

    brain.executor.execute = execute


def test_scrolling_that_moves_the_screen_is_not_stuck():
    brain, provider, backend, _ = _live("scroll 640 400 0 500\n", max_turns=5)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("find the pricing table"))
    assert result.status == "max_turns" and result.turns == 5


def test_the_same_click_that_keeps_changing_the_screen_is_not_stuck():
    """A wizard's Next button sits in the same place on every page: clicking it
    again is progress as long as each click changes the screen."""
    brain, provider, backend, _ = _live("click 900 700\n", max_turns=5)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("finish the setup wizard"))
    assert result.status == "max_turns" and result.turns == 5 and _clicks(backend) == 5
    assert not any("exactly the same actions" in c["messages"][1].content for c in provider.calls)


def test_the_same_click_stops_once_the_screen_stops_changing():
    """The wizard's last page: Next no longer changes anything, so the
    following repeats count and the run ends as stuck."""
    brain, provider, backend, _ = _live("click 900 700\n", max_turns=8)
    run = brain.executor.execute
    pages = iter(range(2))  # the first two clicks turn a page, later ones do nothing

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if next(pages, None) is not None:
            brain.ring.push(
                Frame(b"\xff\xd8page" + bytes([brain.ring.seq]), 1280, 831, brain.ring.newest().t, display=DISPLAY)
            )
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("finish the setup wizard"))
    # Clicks 1-2 turn pages, click 3 changes nothing (warned), the 4th copy is skipped.
    assert result.status == "stuck" and result.turns == 4 and _clicks(backend) == 3
    assert "exactly the same actions as last turn: click 900 700" in provider.calls[3]["messages"][1].content
    assert not any("exactly the same actions" in c["messages"][1].content for c in provider.calls[:3])


def test_scrolling_that_changes_nothing_is_stuck():
    brain, provider, backend, _ = _live("scroll 640 400 0 500\n")
    result = asyncio.run(brain.run("find the pricing table"))
    assert result.status == "stuck" and result.turns == 3


@pytest.mark.parametrize("keys, told", [("cmd+shift+3", "screenshot was taken"), ("cmd+c", "on the clipboard")])
def test_the_done_check_is_told_what_the_screen_cannot_show(monkeypatch, keys, told):
    as_brain_host(monkeypatch, "macos")
    brain, *_ = make(f'press {keys}\ndone "ok"\n', dry_run=False, app_response_timeout_s=0.01)
    asked = []
    decide = brain._decide

    async def spy(questions, **kw):
        asked.append((questions[0].name, kw.get("text", "")))
        return await decide(questions, **kw)

    brain._decide = spy
    asyncio.run(brain.run("do it"))
    assert any(name == "step_done" and told in text for name, text in asked)


def test_the_same_action_is_not_repeated_until_the_turns_run_out(monkeypatch):
    """Live: 13 screenshots, because "done" was refused each time."""
    as_brain_host(monkeypatch, "macos")
    brain, provider, *_ = make(
        ['press cmd+shift+3\ndone "taken"\n'] * 10,
        decider=FakeDecider({"risk": 0, "step_done": 0.08}),
        dry_run=False,
        app_response_timeout_s=0.01,
        max_turns=10,
    )
    result = asyncio.run(brain.run("take a screenshot"))
    assert result.status == "unverified" and result.repeated and len(provider.calls) <= 4
    assert sum(c.startswith("press cmd+shift+3 (ok") for c in brain.confirmed) == 1


def test_vetoes_stop_only_a_run_that_repeats_itself():
    brain, *_ = make("")

    def veto(*acts):
        brain._veto_acts = list(acts)
        return brain._veto_repeats()

    assert not veto("press tab") and not veto("press down") and not veto("press tab")  # different steps: progress
    assert veto("press tab", "press tab")
    assert not veto() and not veto() and veto()  # "done" three times with nothing done


@pytest.mark.parametrize("task, taken", [("take a screenshot and then open my lab folder", 1), ("take 3 screenshots", 4)])
def test_one_screenshot_unless_more_are_asked_for(monkeypatch, task, taken):
    """Live: 12 pictures, turn after turn, with no "done" in between."""
    as_brain_host(monkeypatch, "macos")
    turns = [f'press cmd+shift+3\nopen "Lab {i}"\n' for i in range(4)]
    never_done = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, provider, backend, _ = make(turns, decider=never_done, dry_run=False, app_response_timeout_s=0.01, max_turns=4)
    asyncio.run(brain.run(task))
    assert sum(c.startswith("press cmd+shift+3 (ok") for c in brain.confirmed) == taken


def test_the_planner_remembers_everything_it_did_this_task():
    """Live: with only the last 12 lines, it added the same calendar events over and over."""
    from freefall.brain.prompt import build_context

    done = []
    for i in range(6):
        done += ["press cmd+n (ok)", "wait 1000 (ok)", f'type "Event {i}" (ok)', "wait 800 (ok)", "press return (ok)", "wait 1200 (ok)"]
    text = build_context(task="t", frame=Frame(b"", 100, 100, 0.0), turn=7, max_turns=25, held="none", confirmed=done, feedback=[])
    line = next(x for x in text.splitlines() if x.startswith("Confirmed commands"))
    assert "Event 0" in line and "Event 5" in line and "wait" not in line


def test_the_page_to_keep_is_not_closed():
    from freefall.brain.loop import keeps

    task = "open the wikipedia articles for Mercury, Venus, Earth and Mars in tabs, then close all of them except Earth"
    assert keeps(task, "Earth - Wikipedia") == "Earth"
    assert keeps(task, "Mars - Wikipedia") is None
    assert keeps("close all tabs except the first one", "Your First Page") is None
    assert keeps("keep notes about Earth", "Earth - Wikipedia") is None  # nothing is closed


@pytest.mark.parametrize("title, closed", [("Earth - Wikipedia", 0), ("Mars - Wikipedia", 1)])
def test_closing_is_one_tab_a_turn_and_never_the_one_to_keep(monkeypatch, title, closed):
    from freefall.act import alerts

    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(alerts, "front_title", lambda: title)
    brain, *_ = make('press cmd+w\npress cmd+w\ndone "ok"\n', dry_run=False, app_response_timeout_s=0.01, max_turns=1)
    asyncio.run(brain.run("close all tabs except Earth"))
    assert sum(c.startswith("press cmd+w (ok") for c in brain.confirmed) == closed


def test_an_event_with_one_return_is_not_saved():
    from freefall.brain.loop import unsaved_event

    new = ["press cmd+n (ok)", "wait 1000 (ok)", 'type "Review tomorrow at 4pm" (ok)', "press return (ok)", "wait 1200 (ok)"]
    assert unsaved_event(new) == '"Review tomorrow at 4pm"'
    assert unsaved_event(new + ["press return (ok)"]) is None
    assert unsaved_event(new + ["press return (skipped)"]) == '"Review tomorrow at 4pm"'
    assert unsaved_event(new + ["scroll 700 400 0 -300 (ok)"]) == '"Review tomorrow at 4pm"'  # live: looked for it, then done
    assert unsaved_event(["press cmd+n (ok)"]) is None and unsaved_event([]) is None


def test_done_waits_for_the_event_to_be_saved(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(Brain, "frontmost_app", lambda self: "Calendar")
    brain, *_ = make('done "added"\n', dry_run=False, verify_done=True, app_response_timeout_s=0.01)
    brain.confirmed = ["press cmd+n (ok)", 'type "Review" (ok)', "press return (ok)"]
    assert asyncio.run(brain._verify_done("added")) == 0.0
    assert "press return once more" in brain.feedback[-1]


def test_an_event_changed_after_its_return_is_not_called_unsaved():
    """Live: the event was finished with clicks, and done was refused six times."""
    from freefall.brain.loop import unsaved_event

    new = ["press cmd+n (ok)", 'type "Sync" (ok)', "press return (ok)"]
    assert unsaved_event(new + ["wait 800 (ok)"]) == '"Sync"'
    assert unsaved_event(new + ["click 805 458 (ok)"]) is None


@pytest.mark.parametrize("first, waits", [("press cmd+n", 1), ("press cmd+l", 0)])
def test_typing_waits_for_a_new_window(monkeypatch, first, waits):
    from freefall.brain import loop

    as_brain_host(monkeypatch, "macos")
    slept, real = [], asyncio.sleep

    async def sleep(s, *a):
        slept.append(s)
        await real(0)

    monkeypatch.setattr(loop.asyncio, "sleep", sleep)
    monkeypatch.setattr(loop, "NEW_WINDOW_S", 0.4321)
    brain, *_ = make(f'{first}\ntype "Hello"\ndone "ok"\n', dry_run=False, app_response_timeout_s=0.01, max_turns=1)
    asyncio.run(brain.run("write hello"))
    assert slept.count(0.4321) == waits


def test_a_whole_run_does_not_end_on_an_unsaved_event(monkeypatch):
    """Live: the done line itself is confirmed too, and that hid the missing return."""
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(Brain, "frontmost_app", lambda self: "Calendar")
    script = 'press cmd+n\ntype "Sync"\npress return\ndone "added"\n'
    brain, *_ = make(script, dry_run=False, verify_done=True, app_response_timeout_s=0.01, max_turns=1)
    result = asyncio.run(brain.run("add an event"))
    assert result.status != "done"
    assert any("press return once more" in f for f in brain.feedback)


def test_plans_get_the_plan_hint_and_lists_do_not():
    from freefall.brain.loop import PLAN

    for yes in ("plan a 3 day trip to Tokyo", "please write a study plan", "make me an itinerary for Rome"):
        assert PLAN.match(yes), yes
    for no in ("make a packing list for a beach trip", "in my folder make a folder called Trip", "open Planet Earth", "what's my plan"):
        assert not PLAN.match(no), no


def test_only_switching_apps_gets_a_nudge():
    brain, *_ = make('done "x"\n')
    for app in ("Notes", "Google Chrome", "Notes"):
        brain._turn_actions = [f'open "{app}"']
        brain._after_repeat(None, None)
    assert "only switched apps for 3 turns" in brain.feedback[-1]


@pytest.mark.parametrize(
    "task, script, escapes",
    [
        ("close all tabs except the first one", "click 150 42 right\nwait 5\n", 1),
        ("right click the first tab", "click 150 42 right\n", 0),
        ("close all tabs except the first one", "click 150 42 right\nclick 194 269\n", 0),
    ],
)
def test_a_finished_task_closes_the_menu_it_left_open(monkeypatch, task, script, escapes):
    """Live: Chrome answered nothing until the tab menu Jarvis had left open was closed."""
    as_brain_host(monkeypatch, "macos")
    brain, *_ = make(script + 'done "ok"\n', dry_run=False, app_response_timeout_s=0.01, max_turns=1)
    assert asyncio.run(brain.run(task)).status == "done"
    assert sum(c.startswith("press escape") for c in brain.confirmed) == escapes


def test_finding_facts_to_write_down_gets_the_facts_hint():
    from freefall.brain.loop import FACTS

    for yes in (
        "find a pancake recipe and save its ingredients in a note called Pancakes",
        "find three facts about octopuses on wikipedia and write them in a new TextEdit document",
    ):
        assert FACTS.match(yes), yes
    for no in ("find the current price of bitcoin", "find report.txt and put it in the Archive folder", "make a note called Trip"):
        assert not FACTS.match(no), no


def test_a_sum_said_in_steps_gets_the_brackets_hint():
    from freefall.brain.loop import SUM_STEPS

    for yes in ("compute 17 plus 25, times 3, minus 6", "add 4 and 6, then divide by 2", "12 minus 2 then multiply that by 5"):
        assert SUM_STEPS.search(yes), yes
    for no in ("what is 17 times 23", "compute 5 plus 3 times 2", "set a reminder at 5, call mum", "divide 100 by 4"):
        assert not SUM_STEPS.search(no), no


def test_file_tasks_are_told_to_use_the_direct_commands():
    from freefall.brain.loop import FILES

    for yes in (
        "move report.txt from my JarvisLab folder into its Archive folder", "zip my Photos folder", "move notes.txt to Old",
        "compress the Photos folder into a zip file", "organize my folder: move the .txt files into a Texts folder",
    ):
        assert FILES.search(yes), yes
    for no in ("move this email to the Work folder", "move my note to the Ideas folder", "move the meeting to 3pm", "move the window left"):
        assert not FILES.search(no), no


def test_typing_waits_until_the_new_window_is_there(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from freefall.act import alerts
    from freefall.brain import loop

    def reads(front, *lists):
        left = list(lists)
        monkeypatch.setattr(loop, "NEW_WINDOW_S", 0)
        monkeypatch.setattr(alerts, "app_windows", lambda: left.pop(0) if len(left) > 1 else left[0])
        asyncio.run(loop.Brain._new_window(SimpleNamespace(frontmost_app=lambda: front)))
        return len(lists) - len(left)

    finder, own, new = ("Finder", 1), ("TextEdit", 2), ("TextEdit", 3)
    # starting up: no window yet, its own, the new one, then nothing changes any more
    assert reads("TextEdit", [finder], [finder], [own, finder], [new, own, finder], [new, own, finder], [finder]) == 5
    assert reads("TextEdit", [own], [own], [finder]) == 2  # ready at once
    assert reads("TextEdit", []) == 0  # unknown: never held up
    assert reads("Other", [own]) == 0  # never settles: goes on after the last try


def test_an_address_waits_for_the_bar_and_the_page(monkeypatch):
    from freefall.act import alerts
    from freefall.brain import loop

    as_brain_host(monkeypatch, "macos")
    titles = ["Old page", "Old page", "wiki.org/Venus", "Venus - Wikipedia", "never read"]
    monkeypatch.setattr(alerts, "front_title", lambda: titles.pop(0))
    slept, real = [], asyncio.sleep
    brain, _, backend, _ = make("press cmd+l\ntype \"wiki.org/Venus\\n\"\n", dry_run=False, max_turns=1, app_response_timeout_s=0.01)

    async def nap(s, *a):
        slept.append(s)
        await real(0)

    monkeypatch.setattr(loop.asyncio, "sleep", nap)
    asyncio.run(brain.run("open the Venus article"))
    assert loop.ADDRESS_BAR_S in slept  # not typed into the page
    assert titles == ["never read"]  # waited through the old title and the bare address
    assert brain._page_from is None


def test_moved_files_end_as_done_when_the_planner_goes_on_looking(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    for p, status in ((0.9, "done"), (0.1, "stuck")):
        brain, *_ = make('open "~/Lab"\n', dry_run=False, max_turns=6, early_done_threshold=None, app_response_timeout_s=0.01)
        brain._unseen = ["moved on the Mac: ~/a.txt is now in ~/Lab"]

        async def verdict(summary, p=p):
            return p

        monkeypatch.setattr(brain, "_verify_done", verdict)
        result = asyncio.run(brain.run("move a.txt into Lab"))
        assert result.status == status, (result.status, result.error)
