"""Offline tests for run.py's fix loop: when the agents' tests fail on this machine, the
failures go back to the Lead in the same session, and the new outputs are tested again."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

from test_run_download import FakeClient, real_bundle  # noqa: E402,F401  (fixture reused)


def result(label, ok, output="", summary=None):
    return {"root": label, "label": label, "ok": ok,
            "summary": summary or ("1 passed" if ok else "1 failed"), "output": output}


class FakeRunner:
    def __init__(self, outcome="done", after="done"):
        self.outcome, self.after, self.sent = outcome, after, []

    def follow(self, message):
        assert self.outcome is None, "outcome must be reset before following again"
        self.sent.append(message["content"][0]["text"])
        self.outcome = self.after


# --- the message --------------------------------------------------------------------------

def test_message_has_only_the_failing_suites_and_the_platform():
    text = run.fix_message([result("good", True, "GOOD OUTPUT"), result("bad", False, "E   assert 1 == 2")])
    assert "===== bad =====" in text and "assert 1 == 2" in text
    assert "GOOD OUTPUT" not in text and "===== good" not in text
    assert "Windows" in text and "bundle.zip" in text


def test_long_output_keeps_its_end():
    output = "START\n" + "x" * (run.MAX_FEEDBACK_CHARS * 2) + "\nFAILED tests/test_a.py::test_end"
    text = run.fix_message([result("bad", False, output)])
    assert "test_end" in text and "START" not in text
    assert len(text) < run.MAX_FEEDBACK_CHARS + 2000


# --- the loop -----------------------------------------------------------------------------

def test_failures_go_back_and_a_passing_retest_stops_the_loop():
    runner, retests = FakeRunner(), []
    def retest(n):
        retests.append(n)
        return [result("bad", True)]
    final = run.fix_failures(runner, [result("bad", False, "boom")], 2, retest)
    assert len(runner.sent) == 1 and "boom" in runner.sent[0]
    assert retests == [1] and final[0]["ok"]


def test_rounds_are_capped():
    runner = FakeRunner()
    final = run.fix_failures(runner, [result("bad", False)], 2, lambda n: [result("bad", False)])
    assert len(runner.sent) == 2 and not final[0]["ok"]


@pytest.mark.parametrize("rounds, outcome, results", [
    (0, "done", [result("bad", False)]),              # loop turned off
    (2, "budget_reached", [result("bad", False)]),    # session can't take another turn
    (2, "done", [result("good", True)]),              # nothing failed
    (2, "done", []),                                  # no tests at all
])
def test_no_round_when_not_needed(rounds, outcome, results):
    runner = FakeRunner(outcome=outcome)
    assert run.fix_failures(runner, results, rounds, lambda n: pytest.fail("no retest expected")) == results
    assert runner.sent == []


def test_a_round_that_runs_out_of_budget_ends_the_loop():
    runner = FakeRunner(after="budget_reached")
    run.fix_failures(runner, [result("bad", False)], 3, lambda n: [result("bad", False)])
    assert len(runner.sent) == 1


# --- downloading the fixed bundle ---------------------------------------------------------

def stamped(client, *times):
    """Give the fake's files creation times, in order."""
    real_list = client._list
    def _list(**kw):
        page = real_list(**kw)
        for item, t in zip(page._all, times):
            item.created_at = datetime(2026, 12, 17, 12, t, tzinfo=timezone.utc)
        return page
    client.beta.files.list = _list
    return client


def test_newest_bundle_wins(tmp_path, monkeypatch, real_bundle):
    monkeypatch.setattr(run, "HERE", tmp_path)
    client = stamped(FakeClient([("bundle.zip", b"old, not a zip"), ("bundle.zip", real_bundle)]), 1, 2)
    run.download_outputs(client, "sesn_g")
    assert (tmp_path / "outputs" / "sesn_g" / "textkit" / "words.py").exists()


def test_a_fix_round_skips_the_bundle_it_already_has(tmp_path, monkeypatch, real_bundle):
    monkeypatch.setattr(run, "HERE", tmp_path)
    seen: set = set()
    run.download_outputs(stamped(FakeClient([("bundle.zip", real_bundle)]), 1), "sesn_h", seen=seen)
    assert len(seen) == 1
    # The fixed bundle shows up next to the old one; the old one must not be downloaded again.
    client = stamped(FakeClient([("bundle.zip", real_bundle), ("bundle.zip", real_bundle)]), 1, 5)
    out = tmp_path / "outputs" / "sesn_h-fix1"
    saved = run.download_outputs(client, "sesn_h", out_dir=out, seen=seen)
    assert client.downloaded == ["bundle.zip"] and saved and len(seen) == 2
    assert (out / "textkit" / "words.py").exists()


def test_no_new_bundle_falls_back_to_the_latest_with_a_warning(tmp_path, monkeypatch, capsys, real_bundle):
    monkeypatch.setattr(run, "HERE", tmp_path)
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    seen: set = set()
    run.download_outputs(stamped(FakeClient([("bundle.zip", real_bundle)]), 1), "sesn_i", seen=seen)
    out = tmp_path / "outputs" / "sesn_i-fix1"
    saved = run.download_outputs(stamped(FakeClient([("bundle.zip", real_bundle)]), 1), "sesn_i",
                                 out_dir=out, seen=seen)
    assert saved and "no new bundle.zip" in capsys.readouterr().out


def test_local_test_results_carry_label_and_output(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "HERE", tmp_path)
    project = tmp_path / "outputs" / "sesn_j" / "bad"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "test_bad.py").write_text("def test_x():\n    assert 1 == 2\n")
    [r] = run.run_local_tests(tmp_path / "outputs" / "sesn_j", "sesn_j")
    assert r["label"] == "bad" and "assert 1 == 2" in r["output"]
