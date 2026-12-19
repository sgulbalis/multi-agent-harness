"""Offline tests for resuming a session and for packaging after a budget stop.

A session that hits its budget is paused, not lost. run.py can then (a) spend a small, declared
reserve so the Lead only packages bundle.zip, keeping the folders in the download, and (b) resume
the session later with --resume SESSION --add-cents N."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


class FakeSessions:
    def __init__(self, spent_cents):
        self.spent, self.updates = spent_cents, []

    def retrieve(self, sid):
        return SimpleNamespace(usage=SimpleNamespace(list_cost=SimpleNamespace(amount=str(self.spent))))

    def update(self, sid, **kwargs):
        self.updates.append(kwargs)


def fake_client(spent_cents):
    sessions = FakeSessions(spent_cents)
    return SimpleNamespace(beta=SimpleNamespace(sessions=sessions)), sessions


class FakeRunner:
    def __init__(self, outcome, after="done"):
        self.sid, self.outcome, self.after, self.sent = "sesn_x", outcome, after, []

    def follow(self, message):
        assert self.outcome is None, "outcome must be reset before following again"
        self.sent.append(message["content"][0]["text"])
        self.outcome = self.after


# --- raising the budget ----------------------------------------------------------------------

def test_raise_budget_adds_to_what_was_spent():
    client, sessions = fake_client(205)
    assert run.raise_budget(client, "sesn_x", 150) == 355
    assert sessions.updates == [{"budget": {"type": "limit",
                                            "max_list_cost": {"amount": "355", "currency": "USD"}}}]


def test_raise_budget_refuses_nothing_or_less():
    client, sessions = fake_client(205)
    with pytest.raises(SystemExit):
        run.raise_budget(client, "sesn_x", 0)
    assert sessions.updates == []


# --- packaging after a budget stop -----------------------------------------------------------

def test_budget_stop_spends_only_the_reserve_on_packaging():
    client, sessions = fake_client(205)
    runner = FakeRunner("budget_reached")
    assert run.package_after_budget(client, runner, reserve_cents=15) == 220
    assert sessions.updates[0]["budget"]["max_list_cost"]["amount"] == "220"
    assert len(runner.sent) == 1 and "bundle.zip" in runner.sent[0] and "only" in runner.sent[0].lower()


def test_no_reserve_or_no_budget_stop_does_nothing():
    for outcome, reserve in (("budget_reached", 0), ("done", 15), ("terminated", 15)):
        client, sessions = fake_client(205)
        runner = FakeRunner(outcome)
        assert run.package_after_budget(client, runner, reserve_cents=reserve) is None
        assert sessions.updates == [] and runner.sent == []


# --- resuming without duplicating the log ------------------------------------------------------

def test_runner_remembers_events_already_in_the_log(tmp_path):
    log = tmp_path / "sesn_x.jsonl"
    log.write_text(json.dumps({"id": "sevt_1", "type": "agent.message"}) + "\n"
                   + json.dumps({"id": "sevt_2", "type": "agent.tool_use", "harness_agent": "Builder"}) + "\n"
                   + "not json\n", encoding="utf-8")
    events = SimpleNamespace(send=lambda *a, **k: None)
    client = SimpleNamespace(beta=SimpleNamespace(sessions=SimpleNamespace(events=events)))
    runner = run.Runner(client, "sesn_x", unattended=True, log_path=log)
    assert {"sevt_1", "sevt_2"} <= runner.seen


def test_resumed_outputs_go_to_a_new_folder(tmp_path):
    base = tmp_path / "sesn_x"
    assert run.fresh_dir(base) == base
    base.mkdir()
    assert run.fresh_dir(base) == tmp_path / "sesn_x-resume1"
    (tmp_path / "sesn_x-resume1").mkdir()
    assert run.fresh_dir(base) == tmp_path / "sesn_x-resume2"
