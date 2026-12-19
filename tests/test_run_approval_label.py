"""Offline tests for the approval prompt's label: a worker's call needing approval is cross-posted
to the session stream with its session_thread_id, and the prompt should name the agent (learned
from session.thread_created), not show the raw thread id."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


class Event(SimpleNamespace):
    def model_dump_json(self):
        return json.dumps({k: v for k, v in vars(self).items()})


class FakeEvents:
    def __init__(self):
        self.sent = []

    def send(self, sid, events):
        self.sent.extend(events)


def make_runner(tmp_path):
    events = FakeEvents()
    client = SimpleNamespace(beta=SimpleNamespace(sessions=SimpleNamespace(events=events)))
    return run.Runner(client, "sesn_x", unattended=True, log_path=tmp_path / "log.jsonl"), events


def ask(id, thread=None):
    return Event(id=id, type="agent.tool_use", name="bash", input={"command": "ls"},
                 evaluated_permission="ask", session_thread_id=thread)


def test_worker_approval_names_the_agent(tmp_path, capsys):
    runner, events = make_runner(tmp_path)
    runner.handle(Event(id="e1", type="session.thread_created", agent_name="Builder",
                        session_thread_id="sthr_B"))
    runner.handle(ask("tu1", "sthr_B"))
    out = capsys.readouterr().out
    assert "[Builder] bash" in out
    assert "sthr_B" not in out.split("APPROVAL NEEDED")[1]
    assert events.sent[0]["tool_use_id"] == "tu1" and events.sent[0]["result"] == "deny"


def test_lead_approval_says_lead(tmp_path, capsys):
    runner, _ = make_runner(tmp_path)
    runner.handle(ask("tu2"))
    assert "[lead] bash" in capsys.readouterr().out


def test_unknown_thread_falls_back_to_its_id(tmp_path, capsys):
    runner, _ = make_runner(tmp_path)
    runner.handle(ask("tu3", "sthr_unknown"))
    assert "[sthr_unknown] bash" in capsys.readouterr().out
