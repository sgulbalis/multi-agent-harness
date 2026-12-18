"""Offline tests for run.py's output download and the Lead's packaging command.

No API calls: a fake client stands in for the Files API, paginated like the real one
(20 files per page; `.data` holds only the first page, iterating yields them all).

    pip install -r requirements-dev.txt
    python -m pytest tests
"""

import importlib.util
import io
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("run", HARNESS / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


# --- fakes ------------------------------------------------------------------------------

class FakeDownload:
    def __init__(self, data: bytes):
        self.data = data

    def write_to_file(self, path):
        Path(path).write_bytes(self.data)


class FakePage:
    """Like the SDK's page: .data holds only the first page; iterating yields every page."""

    def __init__(self, items, page_size):
        self.data, self._all = items[:page_size], items
        self.has_more = len(items) > page_size

    def __iter__(self):
        return iter(self._all)


class FakeClient:
    def __init__(self, files, page_size=20):  # files: [(name, bytes)]
        self.files = {f"file_{i}": (name, data) for i, (name, data) in enumerate(files)}
        self.page_size = page_size
        self.downloaded = []
        self.beta = SimpleNamespace(files=SimpleNamespace(list=self._list, download=self._download))

    def _list(self, **_):
        items = [SimpleNamespace(id=i, filename=n, downloadable=True) for i, (n, _) in self.files.items()]
        return FakePage(items, self.page_size)

    def _download(self, file_id):
        name, data = self.files[file_id]
        self.downloaded.append(name)
        return FakeDownload(data)


# --- fixtures ---------------------------------------------------------------------------

@pytest.fixture
def harness_dir(tmp_path, monkeypatch):
    """Point run.py's output folder at a temp dir."""
    monkeypatch.setattr(run, "HERE", tmp_path)
    return tmp_path


@pytest.fixture(scope="module")
def real_bundle(tmp_path_factory) -> bytes:
    """Build a bundle with the exact packaging command from the Lead's prompt."""
    system = tomllib.loads((HARNESS / "harness.toml").read_text(encoding="utf-8"))["lead"]["system"]
    command = re.search(r'cd /mnt/session/outputs && python3 -c "(.*?)" && mv', system).group(1)
    tmp = tmp_path_factory.mktemp("pack")
    zip_path = tmp / "bundle.zip"
    code = command.replace("/tmp/bundle.zip", zip_path.as_posix())

    src = tmp / "src"
    (src / "textkit" / "__pycache__").mkdir(parents=True)
    (src / "tests").mkdir()
    (src / "textkit" / "__init__.py").write_text("pkg")
    (src / "tests" / "__init__.py").write_text("tests")
    (src / "textkit" / "words.py").write_text("w")
    (src / "SUMMARY.md").write_text("s")
    (src / "textkit" / "__pycache__" / "x.pyc").write_text("junk")
    (src / "bundle.zip").write_text("old bundle, must be skipped")
    subprocess.run([sys.executable, "-c", code], cwd=src, check=True)
    return zip_path.read_bytes()


def out_dir(harness_dir, session_id):
    return harness_dir / "outputs" / session_id


# --- the packaging command --------------------------------------------------------------

def test_packaging_command_keeps_folders_and_skips_junk(real_bundle):
    names = sorted(n.replace("\\", "/") for n in zipfile.ZipFile(io.BytesIO(real_bundle)).namelist())
    assert names == ["SUMMARY.md", "tests/__init__.py", "textkit/__init__.py", "textkit/words.py"]


# --- with a bundle ----------------------------------------------------------------------

def test_bundle_is_the_only_download_and_restores_folders(harness_dir, real_bundle):
    client = FakeClient([("words.py", b"w"), ("__init__.py", b"pkg"), ("bundle.zip", real_bundle)])
    saved = run.download_outputs(client, "sesn_a")
    out = out_dir(harness_dir, "sesn_a")
    assert client.downloaded == ["bundle.zip"]
    assert (out / "textkit" / "words.py").read_text() == "w"
    assert (out / "tests" / "__init__.py").read_text() == "tests"
    assert not (out / "bundle.zip").exists()
    assert all(p.relative_to(harness_dir) for p in saved)  # printable relative to the harness


def test_bundle_refuses_paths_outside_the_output_folder(harness_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ok.txt", "fine")
        z.writestr("../evil.txt", "nope")
    run.download_outputs(FakeClient([("bundle.zip", buf.getvalue())]), "sesn_b")
    assert (out_dir(harness_dir, "sesn_b") / "ok.txt").exists()
    assert not (harness_dir / "outputs" / "evil.txt").exists()


def test_bundle_on_a_later_page_is_found(harness_dir, real_bundle):
    # The logkit run: 39 files, bundle.zip on page 2. Only page 1 used to be read.
    files = [(f"f{i}.txt", b"x") for i in range(25)] + [("bundle.zip", real_bundle)]
    client = FakeClient(files, page_size=20)
    run.download_outputs(client, "sesn_c")
    assert client.downloaded == ["bundle.zip"]
    assert (out_dir(harness_dir, "sesn_c") / "textkit" / "words.py").exists()


# --- without a bundle -------------------------------------------------------------------

def test_without_bundle_name_clashes_keep_both_files(harness_dir):
    files = [("__init__.py", b"a"), ("__init__.py", b"b"), ("x.py", b"x")]
    saved = run.download_outputs(FakeClient(files), "sesn_d")
    out = out_dir(harness_dir, "sesn_d")
    assert sorted(p.name for p in saved) == ["__init__.py", "__init__~2.py", "x.py"]
    assert {(out / "__init__.py").read_text(), (out / "__init__~2.py").read_text()} == {"a", "b"}


def test_without_bundle_every_page_is_downloaded(harness_dir):
    saved = run.download_outputs(FakeClient([(f"f{i}.txt", b"x") for i in range(45)], page_size=20), "sesn_e")
    assert len(saved) == 45


def test_no_files_returns_empty(harness_dir, monkeypatch):
    monkeypatch.setattr(run.time, "sleep", lambda _: None)  # skip the indexing-lag retries
    assert run.download_outputs(FakeClient([]), "sesn_f") == []
