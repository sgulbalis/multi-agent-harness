"""Offline tests for run.py's --attach: local files and folders are uploaded, mounted read-only in
the session under /mnt/session/uploads/, and named in the task so the agents know they are there."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


class FakeFiles:
    def __init__(self):
        self.uploaded, self.deleted = [], []

    def upload(self, *, file):
        self.uploaded.append(Path(file).name)
        return SimpleNamespace(id=f"file_{len(self.uploaded)}")

    def delete(self, file_id):
        self.deleted.append(file_id)


def fake_client():
    return SimpleNamespace(files=FakeFiles())


# --- collecting what to attach --------------------------------------------------------------

def test_a_file_mounts_under_its_name(tmp_path):
    (tmp_path / "pack.json").write_text("{}")
    assert run.collect_attachments([tmp_path / "pack.json"]) == [(tmp_path / "pack.json", "/pack.json")]


def test_a_folder_keeps_its_structure_under_its_name(tmp_path):
    notes = tmp_path / "notes"
    (notes / "api").mkdir(parents=True)
    (notes / "a.md").write_text("a")
    (notes / "api" / "b.md").write_text("b")
    mounts = [m for _, m in run.collect_attachments([notes])]
    assert mounts == ["/notes/a.md", "/notes/api/b.md"]


def test_hidden_and_cache_folders_are_skipped(tmp_path):
    proj = tmp_path / "proj"
    for d in (".git", "__pycache__", ".venv", "node_modules"):
        (proj / d).mkdir(parents=True)
        (proj / d / "junk").write_text("x")
    (proj / ".env").write_text("SECRET=1")
    (proj / "main.py").write_text("print(1)")
    assert [m for _, m in run.collect_attachments([proj])] == ["/proj/main.py"]


def test_a_missing_path_stops_before_anything_is_uploaded(tmp_path):
    with pytest.raises(SystemExit, match="not found"):
        run.collect_attachments([tmp_path / "nope.md"])


def test_two_files_with_the_same_mount_path_are_refused(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "x.md").write_text("1")
    (tmp_path / "b" / "x.md").write_text("2")
    with pytest.raises(SystemExit, match="same name"):
        run.collect_attachments([tmp_path / "a" / "x.md", tmp_path / "b" / "x.md"])


def test_more_than_the_session_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "MAX_ATTACH_FILES", 3)
    folder = tmp_path / "many"
    folder.mkdir()
    for i in range(4):
        (folder / f"f{i}.md").write_text("x")
    with pytest.raises(SystemExit, match="at most 3"):
        run.collect_attachments([folder])


# --- uploading and naming them ------------------------------------------------------------

def test_upload_returns_read_only_file_resources(tmp_path):
    (tmp_path / "pack.json").write_text("{}")
    client = fake_client()
    resources, ids = run.upload_attachments(client, [(tmp_path / "pack.json", "/pack.json")])
    assert resources == [{"type": "file", "file_id": "file_1", "mount_path": "/pack.json"}]
    assert ids == ["file_1"] and client.files.uploaded == ["pack.json"]


def test_the_task_names_every_attached_path():
    note = run.attachment_note([(Path("a"), "/pack.json"), (Path("b"), "/notes/a.md")])
    assert "/mnt/session/uploads/pack.json" in note and "/mnt/session/uploads/notes/a.md" in note
    assert "read-only" in note


def test_a_long_list_is_shortened_in_the_task():
    items = [(Path("x"), f"/n/f{i}.md") for i in range(80)]
    note = run.attachment_note(items)
    assert "/mnt/session/uploads/n/f0.md" in note and "and 30 more" in note


def test_uploaded_originals_are_deleted_afterwards():
    client = fake_client()
    run.delete_uploads(client, ["file_1", "file_2"])
    assert client.files.deleted == ["file_1", "file_2"]
