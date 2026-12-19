"""Offline tests for cleanup.py (fake client, tmp folders, no network)."""
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

CLEANUP_PATH = Path(__file__).resolve().parents[1] / "cleanup.py"
_spec = importlib.util.spec_from_file_location("cleanup_under_test", CLEANUP_PATH)
cleanup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleanup)

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
DAY = 86400


def days_ago(n):
    return NOW - timedelta(days=n)


@pytest.fixture(autouse=True)
def no_anthropic_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("ANTHROPIC_"):
            monkeypatch.delenv(name)


def clean_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# --------------------------------------------------------------------------- fakes
def make_session(sid, title, status="idle", age=10, archived_at=None, created_as="dt"):
    created = days_ago(age)
    if created_as == "str":
        created = created.strftime("%Y-%m-%dT%H:%M:%SZ")
    elif created_as == "naive":
        created = created.replace(tzinfo=None)
    return SimpleNamespace(id=sid, title=title, status=status, created_at=created,
                           archived_at=archived_at)


class FakeSessions:
    def __init__(self, sessions, page_size=2, fail_ids=(), retrieve_status=None):
        self.sessions = sessions
        self.page_size = page_size
        self.fail_ids = set(fail_ids)
        self.retrieve_status = dict(retrieve_status or {})
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(("list", kwargs))
        start = int(kwargs.get("page") or 0)  # ignores server-side filters on purpose
        chunk = self.sessions[start:start + self.page_size]
        nxt = start + self.page_size
        return SimpleNamespace(data=chunk, prev_page=None,
                               next_page=str(nxt) if nxt < len(self.sessions) else None)

    def retrieve(self, sid):
        self.calls.append(("retrieve", sid))
        s = next(x for x in self.sessions if x.id == sid)
        return SimpleNamespace(id=sid, status=self.retrieve_status.get(sid, s.status),
                               archived_at=s.archived_at)

    def archive(self, sid):
        self.calls.append(("archive", sid))
        if sid in self.fail_ids:
            raise RuntimeError(f"boom {sid}")
        return SimpleNamespace(id=sid)

    def delete(self, sid):  # must never be called
        pytest.fail("sessions.delete was called")


class FakeClient:
    def __init__(self, sessions, **kw):
        self.sessions_api = FakeSessions(sessions, **kw)
        self.beta = SimpleNamespace(sessions=self.sessions_api)

    def calls(self, name=None):
        return [c for c in self.sessions_api.calls if name is None or c[0] == name]

    def archived(self):
        return [c[1] for c in self.calls("archive")]


def standard_sessions():
    return [
        make_session("sesn_old1", "harness: old one", age=10),
        make_session("sesn_old2", "harness: old terminated", status="terminated", age=30, created_as="str"),
        make_session("sesn_new", "harness: fresh", age=1),
        make_session("sesn_run", "harness: running", status="running", age=20),
        make_session("sesn_resch", "harness: resched", status="rescheduling", age=20),
        make_session("sesn_x1", "harnessX: y", age=20),
        make_session("sesn_x2", "Harness: z", age=20),
        make_session("sesn_x3", "other: harness: w", age=20),
        make_session("sesn_none", None, age=20),
        make_session("sesn_arch", "harness: archived", age=20, archived_at="2026-03-01T00:00:00Z"),
        make_session("sesn_old3", "harness: naive date", age=15, created_as="naive"),
    ]


OLD_SESSIONS = {"sesn_old1", "sesn_old2", "sesn_old3"}


def mkdir_aged(path, age_days):
    path.mkdir(parents=True)
    (path / "sub").mkdir()
    (path / "sub" / "result.txt").write_text("data", encoding="utf-8")
    ts = (days_ago(age_days)).timestamp()
    os.utime(path, (ts, ts))  # after the contents exist, so the folder keeps this mtime


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "root"
    base.mkdir()
    (base / "harness.toml").write_text('[session]\ntitle_prefix = "harness"\n', encoding="utf-8")
    (base / "state.json").write_text("{}", encoding="utf-8")
    (base / "logs").mkdir()
    (base / "logs" / "x.jsonl").write_text("{}\n", encoding="utf-8")
    out = base / "outputs"
    out.mkdir()
    mkdir_aged(out / "sesn_old1", 10)
    mkdir_aged(out / "sesn_old1-fix1", 9)
    mkdir_aged(out / "sesn_new", 1)
    (out / "notes.txt").write_text("keep me", encoding="utf-8")
    old_file = out / "old_plain.txt"
    old_file.write_text("keep me too", encoding="utf-8")
    ts = days_ago(100).timestamp()
    os.utime(old_file, (ts, ts))
    (tmp_path / "sibling").mkdir()
    (tmp_path / "sibling" / "keep.txt").write_text("sib", encoding="utf-8")
    return base


OLD_FOLDERS = {"sesn_old1", "sesn_old1-fix1"}


def run(root, *argv, client=None):
    return cleanup.main(list(argv), client=client, root=root, now=NOW)


def folders_left(root):
    return {p.name for p in (root / "outputs").iterdir() if p.is_dir()}


def snapshot(base):
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*"))


# --------------------------------------------------------------------------- (a) dry run
def test_dry_run_changes_nothing(root, capsys):
    client = FakeClient(standard_sessions())
    before = snapshot(root.parent)
    assert run(root, client=client) == 0
    out = capsys.readouterr().out
    assert client.calls("archive") == [] and client.calls("retrieve") == []
    assert [c[0] for c in client.sessions_api.calls] == ["list"] * len(client.calls())
    assert snapshot(root.parent) == before
    assert ("Dry run: would archive 3 session(s) and remove 2 folder(s) older than "
            "7 days. Nothing was changed; add --apply to do it.") in out
    for sid in OLD_SESSIONS:
        assert f"would archive {sid}" in out
    assert "would remove outputs/sesn_old1/" in out
    assert "would remove outputs/sesn_old1-fix1/" in out


def test_pagination_follows_cursor_with_same_filters(root):
    client = FakeClient(standard_sessions(), page_size=2)
    run(root, "--sessions-only", client=client)
    lists = [c[1] for c in client.calls("list")]
    assert len(lists) == 6  # 11 sessions, page size 2
    assert "page" not in lists[0]
    assert [k["page"] for k in lists[1:]] == ["2", "4", "6", "8", "10"]
    for k in lists:
        assert k["statuses"] == ["idle", "terminated"]
        assert k["limit"] == 100
        assert k["created_at_lt"] == days_ago(7) and k["created_at_lt"].tzinfo is not None
        assert "betas" not in k


# --------------------------------------------------------------------------- (b) prefix
def test_prefix_filter(root):
    sessions = [
        make_session("sesn_a", "harness: x"),
        make_session("sesn_b", "harnessX: y"),
        make_session("sesn_c", "Harness: z"),
        make_session("sesn_d", "other: harness: w"),
        make_session("sesn_e", None),
        make_session("sesn_f", "harness:no space"),
    ]
    client = FakeClient(sessions)
    assert run(root, "--apply", "--sessions-only", client=client) == 0
    assert client.archived() == ["sesn_a"]


def test_prefix_comes_from_harness_toml(root):
    (root / "harness.toml").write_text('[session]\ntitle_prefix = "team"\n', encoding="utf-8")
    client = FakeClient([make_session("sesn_a", "team: x"), make_session("sesn_b", "harness: y")])
    run(root, "--apply", "--sessions-only", client=client)
    assert client.archived() == ["sesn_a"]


def test_prefix_defaults_to_harness_without_toml(root):
    (root / "harness.toml").unlink()
    client = FakeClient([make_session("sesn_a", "harness: x"), make_session("sesn_b", "team: y")])
    run(root, "--apply", "--sessions-only", client=client)
    assert client.archived() == ["sesn_a"]


# --------------------------------------------------------------------------- (c) age
def test_age_filter_sessions_and_folders(root):
    client = FakeClient(standard_sessions())
    assert run(root, "--apply", client=client) == 0
    assert set(client.archived()) == OLD_SESSIONS
    assert folders_left(root) == {"sesn_new"}


def test_older_than_changes_cutoff(root):
    client = FakeClient(standard_sessions())
    run(root, "--apply", "--older-than", "12", client=client)
    assert set(client.archived()) == {"sesn_old2", "sesn_old3"}
    assert folders_left(root) == {"sesn_old1", "sesn_old1-fix1", "sesn_new"}
    client = FakeClient(standard_sessions())
    run(root, "--apply", "--older-than", "0.5", client=client)
    assert set(client.archived()) == OLD_SESSIONS | {"sesn_new"}
    assert folders_left(root) == set()


def test_older_than_validation(root, capsys):
    for bad in ("-1", "abc", "nan"):
        with pytest.raises(SystemExit) as exc:
            run(root, "--older-than", bad, client=FakeClient([]))
        assert exc.value.code == 2
    assert run(root, "--older-than", "0", "--outputs-only") == 0


def test_only_flags_are_exclusive(root):
    with pytest.raises(SystemExit) as exc:
        run(root, "--sessions-only", "--outputs-only", client=FakeClient([]))
    assert exc.value.code == 2


# --------------------------------------------------------------------------- (d) running
def test_running_and_rescheduling_never_archived(root):
    client = FakeClient(standard_sessions())
    run(root, "--apply", "--sessions-only", client=client)
    assert "sesn_run" not in client.archived() and "sesn_resch" not in client.archived()


def test_status_changed_to_running_before_archive(root, capsys):
    client = FakeClient(standard_sessions(), retrieve_status={"sesn_old1": "running"})
    assert run(root, "--apply", "--sessions-only", client=client) == 0
    out = capsys.readouterr().out
    assert "sesn_old1" not in client.archived()
    assert set(client.archived()) == {"sesn_old2", "sesn_old3"}
    assert "skipped sesn_old1: now running" in out
    assert "FAILED" not in out


# --------------------------------------------------------------------------- (e) apply
def test_apply_archives_and_removes_exactly_the_right_things(root, capsys):
    client = FakeClient(standard_sessions())
    assert run(root, "--apply", client=client) == 0
    out = capsys.readouterr().out
    assert sorted(client.archived()) == sorted(OLD_SESSIONS)
    assert len(client.archived()) == 3
    assert folders_left(root) == {"sesn_new"}
    assert "archived sesn_old1  harness: old one" in out
    assert "removed outputs/sesn_old1/" in out
    assert "Archived 3 of 3 session(s), removed 2 of 2 folder(s)." in out


# --------------------------------------------------------------------------- (f) failures
def test_failed_archive_is_reported_and_others_continue(root, capsys):
    client = FakeClient(standard_sessions(), fail_ids={"sesn_old2"})
    assert run(root, "--apply", client=client) == 1
    out = capsys.readouterr().out
    assert set(client.archived()) == OLD_SESSIONS  # all attempted
    assert "FAILED to archive sesn_old2: boom sesn_old2" in out
    assert "Archived 2 of 3 session(s), removed 2 of 2 folder(s); 1 failed." in out
    assert out.count("FAILED to archive sesn_old2") == 2  # inline and in the final list
    assert folders_left(root) == {"sesn_new"}


def test_failed_removal_continues(root, monkeypatch, capsys):
    real = cleanup._rmtree

    def flaky(path):
        if Path(path).name == "sesn_old1":
            raise PermissionError("locked by test")
        real(path)

    monkeypatch.setattr(cleanup, "_rmtree", flaky)
    assert run(root, "--apply", "--outputs-only") == 1
    out = capsys.readouterr().out
    assert "FAILED to remove outputs/sesn_old1/: locked by test" in out
    assert folders_left(root) == {"sesn_old1", "sesn_new"}


def test_listing_failure_is_exit_1(root, capsys):
    client = FakeClient([])

    def broken_list(**kw):
        raise RuntimeError("no auth")

    client.sessions_api.list = broken_list
    assert run(root, "--apply", client=client) == 1
    cap = capsys.readouterr()
    assert "could not list sessions: no auth" in cap.err
    assert folders_left(root) == {"sesn_new"}  # outputs part still done


def test_sessions_cannot_start(root, monkeypatch, capsys):
    def no_client():
        raise RuntimeError("missing api key")

    monkeypatch.setattr(cleanup, "_make_client", no_client)
    assert run(root, "--apply") == 1
    cap = capsys.readouterr()
    assert "cannot start the sessions part: missing api key" in cap.err
    assert folders_left(root) == {"sesn_new"}


def test_sessions_cannot_start_sessions_only(root, monkeypatch, capsys):
    monkeypatch.setattr(cleanup, "_make_client", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert run(root, "--apply", "--sessions-only") == 1
    assert folders_left(root) == {"sesn_old1", "sesn_old1-fix1", "sesn_new"}


# --------------------------------------------------------------------------- (g) safety
def test_nothing_outside_old_folders_changes(root):
    before = snapshot(root.parent)
    run(root, "--apply", "--outputs-only")
    after = snapshot(root.parent)
    removed = set(before) - set(after)
    assert not set(after) - set(before)
    assert all(r.startswith(("root/outputs/sesn_old1/", "root/outputs/sesn_old1-fix1/"))
               or r in ("root/outputs/sesn_old1", "root/outputs/sesn_old1-fix1") for r in removed)
    assert (root / "harness.toml").read_text(encoding="utf-8").startswith("[session]")
    assert (root / "state.json").is_file() and (root / "logs" / "x.jsonl").is_file()
    assert (root.parent / "sibling" / "keep.txt").is_file()
    assert (root / "outputs" / "notes.txt").is_file()
    assert (root / "outputs" / "old_plain.txt").is_file()  # old, but a plain file


def test_symlinked_child_is_not_followed(root, tmp_path, capsys):
    target = tmp_path / "sibling"
    link = root / "outputs" / "sesn_link"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    ts = days_ago(50).timestamp()
    os.utime(target, (ts, ts))
    assert run(root, "--apply", "--outputs-only") == 0
    assert link.is_symlink()
    assert (target / "keep.txt").is_file()
    assert "skipped outputs/sesn_link/" in capsys.readouterr().out


def test_symlinked_outputs_is_refused(root, tmp_path, capsys):
    real = tmp_path / "elsewhere"
    shutil.move(str(root / "outputs"), str(real))
    try:
        os.symlink(real, root / "outputs", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    assert run(root, "--apply", "--outputs-only") == 1
    assert (real / "sesn_old1" / "sub" / "result.txt").is_file()
    assert "refusing to clean outputs/" in capsys.readouterr().err


def test_remove_folder_refuses_path_outside_outputs(root, tmp_path):
    with pytest.raises(RuntimeError):
        cleanup._remove_folder(tmp_path / "sibling", root / "outputs")
    with pytest.raises(RuntimeError):
        cleanup._remove_folder(root / "outputs", root / "outputs")
    assert (tmp_path / "sibling" / "keep.txt").is_file()


def test_missing_outputs_is_fine(root):
    shutil.rmtree(root / "outputs")
    assert run(root, "--apply", "--outputs-only") == 0


# --------------------------------------------------------------------------- (h) only flags
def test_sessions_only_touches_no_folder(root):
    before = snapshot(root.parent)
    client = FakeClient(standard_sessions())
    assert run(root, "--apply", "--sessions-only", client=client) == 0
    assert set(client.archived()) == OLD_SESSIONS
    assert snapshot(root.parent) == before


def test_outputs_only_needs_no_client(root, monkeypatch):
    def forbidden():
        pytest.fail("a client was built")

    monkeypatch.setattr(cleanup, "_make_client", forbidden)
    assert run(root, "--apply", "--outputs-only") == 0
    assert folders_left(root) == {"sesn_new"}


def test_outputs_only_makes_no_client_call(root):
    client = FakeClient(standard_sessions())
    run(root, "--apply", "--outputs-only", client=client)
    assert client.sessions_api.calls == []


def test_dry_run_lists_failures(root, capsys):
    client = FakeClient([])

    def broken_list(**kw):
        raise RuntimeError("no auth")

    client.sessions_api.list = broken_list
    assert run(root, client=client) == 1
    out = capsys.readouterr().out
    assert "Failures:" in out and "could not list sessions: no auth" in out
    assert folders_left(root) == {"sesn_old1", "sesn_old1-fix1", "sesn_new"}


def test_anthropic_not_imported_by_module():
    assert "anthropic" not in {
        line.split()[1].split(".")[0] for line in
        CLEANUP_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith(("import ", "from "))}


# --------------------------------------------------------------------------- (i) read-only
def test_read_only_file_is_removed(root):
    victim = root / "outputs" / "sesn_old1" / "sub" / "result.txt"
    victim.chmod(stat.S_IREAD)
    (victim.parent).chmod(stat.S_IREAD | stat.S_IEXEC) if os.name != "nt" else None
    try:
        # On POSIX a read-only parent dir is what blocks unlink; the handler must fix it too.
        assert run(root, "--apply", "--outputs-only") == 0
    finally:
        if victim.parent.exists():
            victim.parent.chmod(stat.S_IRWXU)
    assert not (root / "outputs" / "sesn_old1").exists()


# --------------------------------------------------------------------------- (j)(k)(l) subprocess
@pytest.fixture
def copied(tmp_path):
    h = tmp_path / "h"
    h.mkdir()
    shutil.copy(CLEANUP_PATH, h / "cleanup.py")
    (h / "harness.toml").write_text('[session]\ntitle_prefix = "harness"\n', encoding="utf-8")
    (h / "outputs").mkdir()
    return h


def mkdir_aged_real(path, age_days):
    """Like mkdir_aged, but relative to the real clock: a subprocess can't be
    given the fixed NOW, so its folders must be old compared with today."""
    path.mkdir(parents=True)
    (path / "sub").mkdir()
    (path / "sub" / "result.txt").write_text("data", encoding="utf-8")
    ts = time.time() - age_days * DAY
    os.utime(path, (ts, ts))


def run_cli(cwd, script, *args):
    return subprocess.run([sys.executable, str(script), *args], cwd=str(cwd),
                          env=clean_env(), capture_output=True, timeout=120)


def test_subprocess_from_other_cwd(copied, tmp_path):
    mkdir_aged_real(copied / "outputs" / "sesn_old", 30)
    mkdir_aged_real(copied / "outputs" / "sesn_new", 0)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    mkdir_aged_real(elsewhere / "outputs" / "sesn_old", 30)  # decoy in the cwd
    proc = run_cli(elsewhere, copied / "cleanup.py", "--outputs-only", "--apply")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == b""
    assert not (copied / "outputs" / "sesn_old").exists()
    assert (copied / "outputs" / "sesn_new").is_dir()
    assert (elsewhere / "outputs" / "sesn_old").is_dir()
    assert b"removed outputs/sesn_old/" in proc.stdout
    assert b"\r" not in proc.stdout


def test_subprocess_usage_error_exit_2(copied):
    proc = run_cli(copied, "cleanup.py", "--older-than", "-3")
    assert proc.returncode == 2


def test_closed_pipe_exits_quietly(copied):
    out = copied / "outputs"
    ts = time.time() - 60 * DAY
    for i in range(4000):
        d = out / f"s{i}"
        d.mkdir()
        os.utime(d, (ts, ts))
    proc = subprocess.Popen([sys.executable, "cleanup.py", "--outputs-only"], cwd=str(copied),
                            env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    first = proc.stdout.read(50)
    assert first.startswith(b"would remove")
    proc.stdout.close()
    try:
        proc.wait(timeout=60)
        err = proc.stderr.read()
    finally:
        proc.stderr.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0
    assert err == b""
    assert len(list(out.iterdir())) == 4000  # dry run


def test_utf8_stdout_via_subprocess(copied):
    name = "sesn_\u65e5\u672c\U0001F600"
    try:
        mkdir_aged_real(copied / "outputs" / name, 30)
    except OSError:
        pytest.skip("file system cannot store this name")
    proc = run_cli(copied, "cleanup.py", "--outputs-only")
    assert proc.returncode == 0, proc.stderr
    assert name.encode("utf-8") in proc.stdout
    assert proc.stderr == b""


def test_utf8_title_via_main(root, capsys):
    title = "harness: \u65e5\u672c\u8a9e \U0001F680 \u043f\u0440\u0438\u0432\u0435\u0442"
    client = FakeClient([make_session("sesn_u", title)])
    assert run(root, "--sessions-only", client=client) == 0
    assert title in capsys.readouterr().out
    assert run(root, "--apply", "--sessions-only", client=client) == 0
    assert f"archived sesn_u  {title}" in capsys.readouterr().out
