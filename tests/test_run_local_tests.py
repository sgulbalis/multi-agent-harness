"""Offline tests for run.py's local test run: after a download, the agents' pytest suites
run on this machine, because Windows-only problems never show up in the Linux sandbox."""

import importlib.util
import textwrap
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


def make_project(root: Path, name: str, body: str) -> Path:
    project = root / name
    (project / "tests").mkdir(parents=True)
    (project / "tests" / f"test_{name}.py").write_text(textwrap.dedent(body), encoding="utf-8")
    return project


@pytest.fixture
def out(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "HERE", tmp_path)
    folder = tmp_path / "outputs" / "sesn_x"
    folder.mkdir(parents=True)
    return folder


def test_finds_every_project_and_reports_pass_and_fail(out):
    make_project(out, "good", "def test_ok():\n    assert True\n")
    make_project(out, "bad", "def test_broken():\n    assert 1 == 2\n")
    results = run.run_local_tests(out, "sesn_x")
    by_name = {Path(r["root"]).name: r for r in results}
    assert set(by_name) == {"good", "bad"}
    assert by_name["good"]["ok"] and "1 passed" in by_name["good"]["summary"]
    assert not by_name["bad"]["ok"] and "1 failed" in by_name["bad"]["summary"]


def test_tests_folder_at_the_top_level_runs_from_the_output_folder(out):
    (out / "tests").mkdir()
    (out / "tests" / "test_top.py").write_text("def test_ok():\n    assert True\n")
    results = run.run_local_tests(out, "sesn_x")
    assert [Path(r["root"]) for r in results] == [out]
    assert results[0]["ok"]


def test_folders_named_tests_without_test_files_are_ignored(out):
    (out / "docs" / "tests").mkdir(parents=True)
    (out / "docs" / "tests" / "notes.md").write_text("not a test")
    assert run.run_local_tests(out, "sesn_x") == []


def test_full_output_is_saved_to_the_log_folder(out, tmp_path):
    make_project(out, "good", "def test_ok():\n    assert True\n")
    run.run_local_tests(out, "sesn_x")
    log = tmp_path / "logs" / "sesn_x-local-tests.txt"
    assert log.exists() and "1 passed" in log.read_text(encoding="utf-8")


def test_no_pycache_or_pytest_cache_left_in_the_outputs(out):
    make_project(out, "good", "import helper\ndef test_ok():\n    assert helper.X == 1\n")
    (out / "good" / "tests" / "helper.py").write_text("X = 1\n")
    run.run_local_tests(out, "sesn_x")
    leftovers = [p.name for p in out.rglob("*") if p.name in ("__pycache__", ".pytest_cache")]
    assert leftovers == []


def test_missing_pytest_is_reported_not_crashed(out, monkeypatch, capsys):
    make_project(out, "good", "def test_ok():\n    assert True\n")
    monkeypatch.setattr(run.importlib.util, "find_spec", lambda name: None)
    assert run.run_local_tests(out, "sesn_x") == []
    assert "pytest is not installed" in capsys.readouterr().out


def test_anthropic_credentials_are_hidden_from_agent_tests(out, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-test-not-real")
    make_project(out, "spy", "import os\ndef test_no_key():\n"
                 "    assert not [k for k in os.environ if k.upper().startswith('ANTHROPIC_')]\n")
    [r] = run.run_local_tests(out, "sesn_x")
    assert r["ok"], r["summary"]
