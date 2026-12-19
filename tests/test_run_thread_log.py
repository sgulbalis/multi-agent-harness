"""Offline tests for run.py's thread logging: the session stream carries only the Lead's thread, so
after each round run.py fetches every agent's thread, appends the events it hasn't logged yet
(tagged with the agent's name) and prints a per-agent tool summary with error codes."""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


class FakeEvent:
    def __init__(self, id, type, **fields):
        self.id, self.type, self._fields = id, type, {"id": id, "type": type, **fields}
        for k, v in fields.items():
            setattr(self, k, v)

    def to_dict(self):
        return dict(self._fields)


def use(id, name):
    return FakeEvent(id, "agent.tool_use", name=name, input={})


def result(id, tool_use_id, error_text=None):
    content = [{"type": "text", "text": error_text or "ok"}]
    return FakeEvent(id, "agent.tool_result", tool_use_id=tool_use_id, is_error=bool(error_text), content=content)


def fake_client(threads):
    """threads: {agent name: [events]}"""
    listed = [SimpleNamespace(id=f"sthr_{i}", agent=SimpleNamespace(name=n)) for i, n in enumerate(threads)]
    events = {f"sthr_{i}": evs for i, evs in enumerate(threads.values())}
    return SimpleNamespace(beta=SimpleNamespace(sessions=SimpleNamespace(threads=SimpleNamespace(
        list=lambda sid: listed,
        events=SimpleNamespace(list=lambda thread_id, session_id: events[thread_id]),
    ))))


RESEARCHER = [
    use("e1", "web_fetch"), result("e2", "e1", "Web fetch error: url_not_allowed \u2014 github.com is outside"),
    use("e3", "web_search"), result("e4", "e3"),
    use("e5", "web_fetch"), result("e6", "e5", "Web fetch error: url_not_in_prior_context \u2014 not shown"),
    use("e7", "web_fetch"), result("e8", "e7"),
]


def test_only_events_not_yet_logged_are_appended_with_their_agent():
    client = fake_client({"Lead": [FakeEvent("L1", "agent.message")], "Researcher": RESEARCHER})
    log, seen = io.StringIO(), {"L1"}
    new = run.log_thread_events(client, "sesn_x", log, seen)
    lines = [json.loads(line) for line in log.getvalue().splitlines()]
    assert [line["id"] for line in lines] == [e.id for e in RESEARCHER]
    assert {line["harness_agent"] for line in lines} == {"Researcher"}
    assert len(new) == len(RESEARCHER) and "e8" in seen


def test_a_second_call_appends_nothing_new():
    client = fake_client({"Researcher": RESEARCHER})
    log, seen = io.StringIO(), set()
    run.log_thread_events(client, "sesn_x", log, seen)
    first = log.getvalue()
    assert run.log_thread_events(client, "sesn_x", log, seen) == []
    assert log.getvalue() == first


def test_summary_counts_calls_and_error_codes_per_agent():
    lines = run.tool_summary([("Researcher", e) for e in RESEARCHER])
    assert lines == ["Researcher: web_fetch \u00d73 (2 errors: url_not_allowed \u00d71, url_not_in_prior_context \u00d71), "
                     "web_search \u00d71"]


def test_summary_of_an_error_without_a_code():
    events = [use("u", "bash"), result("r", "u", "something broke")]
    assert run.tool_summary([("Builder", e) for e in events]) == ["Builder: bash \u00d71 (1 error: error \u00d71)"]


def test_no_tool_calls_means_no_summary():
    assert run.tool_summary([("Lead", FakeEvent("m", "agent.message"))]) == []
