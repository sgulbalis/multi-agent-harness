#!/usr/bin/env python3
"""Housekeeping for the multi-agent harness: archive old Console sessions and
remove old local outputs/ folders.  Dry run by default; add --apply to act.

Usage:
    python cleanup.py [--older-than DAYS] [--apply] [--sessions-only | --outputs-only]

Part 1 - Console sessions: archives (never deletes) sessions whose title starts
with "<[session].title_prefix from harness.toml>: ", whose status is idle or
terminated, that are not archived yet and were created more than DAYS ago.
Part 2 - outputs/: removes direct child folders of outputs/ whose own
modification time is older than DAYS.  Nothing else is ever touched.

Exit status: 0 ok, 1 something failed, 2 usage error.
"""
import argparse
import errno
import os
import shutil
import stat
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_PREFIX = "harness"  # same default as run.py
ARCHIVABLE = ("idle", "terminated")  # never "running" / "rescheduling"
PAGE_SIZE = 100


# --------------------------------------------------------------------------- helpers
def _one_line(text):
    return " ".join(str(text).split())


def _fmt_dt(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _to_utc_datetime(value):
    """created_at may be a datetime or an ISO string (the SDK type was not
    confirmed in the docs).  Naive values are treated as UTC.  None if unusable."""
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _now_utc(now):
    """now: None (real clock), a tz-aware datetime, or a POSIX timestamp."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return _to_utc_datetime(now)
    return datetime.fromtimestamp(float(now), timezone.utc)


def _rel(path, root):
    return Path(path).relative_to(root).as_posix()


def _is_link(path):
    """True for a symlink or a Windows junction (mount point).  Other reparse
    points, such as OneDrive cloud placeholders, are ordinary folders here: a
    harness inside a OneDrive-synced Documents folder must still be cleaned."""
    p = Path(path)
    if os.path.islink(p):
        return True
    is_junction = getattr(p, "is_junction", None)  # Python >= 3.12
    if is_junction is not None:
        return is_junction()
    try:  # Python 3.11 on Windows: check the reparse tag directly
        tag = getattr(os.lstat(p), "st_reparse_tag", 0)
    except OSError:
        return False
    return tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _read_prefix(config_path):
    """[session].title_prefix from harness.toml, default "harness" like run.py."""
    if not config_path.is_file():
        return DEFAULT_PREFIX
    with open(config_path, "rb") as fh:  # tomllib needs binary mode
        cfg = tomllib.load(fh).get("session", {})
    prefix = cfg.get("title_prefix", DEFAULT_PREFIX)
    if not isinstance(prefix, str):
        raise ValueError("[session].title_prefix in harness.toml must be a string")
    return prefix


# --------------------------------------------------------------------------- sessions
def _make_client():
    """Build the real client.  anthropic is imported here, lazily, so that the
    tests and --outputs-only never import it."""
    import anthropic

    return anthropic.Anthropic()


def _iter_session_pages(client, cutoff):
    """Yield lists of sessions, following the page cursor explicitly.
    https://platform.claude.com/docs/en/api/python/beta/sessions/list
    (GET /v1/sessions; a cursor must be reused with the same filters and order.)
    """
    kwargs = dict(
        statuses=list(ARCHIVABLE),
        created_at_lt=cutoff,  # tz-aware UTC datetime
        limit=PAGE_SIZE,
    )
    page = client.beta.sessions.list(**kwargs)
    seen = set()
    while True:
        yield list(page.data)
        cursor = page.next_page
        if not cursor or cursor in seen:
            return
        seen.add(cursor)
        page = client.beta.sessions.list(page=cursor, **kwargs)


def _is_candidate(session, prefix, cutoff):
    """Client-side re-check of every filter; the server filter is not trusted."""
    title = getattr(session, "title", None)
    if not isinstance(title, str) or not title.startswith(prefix + ": "):
        return False
    if getattr(session, "status", None) not in ARCHIVABLE:
        return False
    if getattr(session, "archived_at", None):
        return False
    created = _to_utc_datetime(getattr(session, "created_at", None))
    return created is not None and created < cutoff


def _find_sessions(client, prefix, cutoff, failures):
    found = []
    try:
        for page in _iter_session_pages(client, cutoff):
            found.extend(s for s in page if _is_candidate(s, prefix, cutoff))
    except Exception as exc:  # keep whatever was listed so far
        msg = f"could not list sessions: {_one_line(exc) or type(exc).__name__}"
        failures.append(msg)
        print(f"cleanup: {msg}", file=sys.stderr)
    return found


# --------------------------------------------------------------------------- outputs
def _rmtree(path):
    """rmtree that clears the read-only bit (Windows) and retries."""
    if sys.version_info >= (3, 12):

        def onexc(func, p, exc):
            os.chmod(p, stat.S_IWRITE)
            func(p)

        shutil.rmtree(path, onexc=onexc)
    else:

        def onerror(func, p, exc_info):
            os.chmod(p, stat.S_IWRITE)
            func(p)

        shutil.rmtree(path, onerror=onerror)


def _find_folders(outputs, cutoff_ts, root, failures, notes):
    """Direct child directories of outputs/ older than the cutoff."""
    if not os.path.lexists(outputs):
        return []
    if _is_link(outputs):
        msg = f"refusing to clean {_rel(outputs, root)}/: it is a symlink or junction"
        failures.append(msg)
        print(f"cleanup: {msg}", file=sys.stderr)
        return []
    found = []
    try:
        with os.scandir(outputs) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        msg = f"could not read {_rel(outputs, root)}/: {_one_line(exc)}"
        failures.append(msg)
        print(f"cleanup: {msg}", file=sys.stderr)
        return []
    for entry in entries:
        path = Path(entry.path)
        try:
            if _is_link(path):
                notes.append(f"skipped {_rel(path, root)}/ (symlink or junction)")
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue  # plain files in outputs/ are left alone
            mtime = os.stat(path).st_mtime
        except OSError as exc:
            failures.append(f"could not inspect {_rel(path, root)}/: {_one_line(exc)}")
            continue
        if mtime < cutoff_ts:
            found.append((path, mtime))
    return found


def _remove_folder(path, outputs):
    if _is_link(path):
        raise RuntimeError("is a symlink or junction")
    real, real_out = path.resolve(), outputs.resolve()
    if real == real_out or real_out not in real.parents:  # explicit: survives python -O
        raise RuntimeError("resolved path is not strictly inside outputs/")
    _rmtree(path)


# --------------------------------------------------------------------------- main
def _build_parser():
    def days(text):
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
        if not value >= 0 or value == float("inf"):
            raise argparse.ArgumentTypeError("must be a number >= 0")
        return value

    parser = argparse.ArgumentParser(
        prog="cleanup.py",
        description="Archive old harness Console sessions and remove old outputs/ "
        "folders. Dry run unless --apply is given.",
    )
    parser.add_argument("--older-than", type=days, default=7.0, metavar="DAYS",
                        help="age cutoff in days (float >= 0, default 7)")
    parser.add_argument("--apply", action="store_true",
                        help="really archive/remove (default: dry run)")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--sessions-only", action="store_true",
                      help="only archive sessions; touch no folder")
    only.add_argument("--outputs-only", action="store_true",
                      help="only clean outputs/; no API client or key needed")
    return parser


def _print_failures(failures):
    if failures:
        print("Failures:")
        for msg in failures:
            print(f"  {msg}")


def _fmt_days(days):
    return f"{days:g}"


def main(argv=None, *, client=None, root=None, now=None):
    """Run the cleanup; returns the exit status.

    client: object with .beta.sessions.list/retrieve/archive (default: the real
            anthropic client, built lazily).
    root:   folder holding harness.toml and outputs/ (default: this file's folder).
    now:    current time: a tz-aware datetime or a POSIX timestamp (default: clock).
    """
    args = _build_parser().parse_args(argv)
    root = Path(root).resolve() if root is not None else HERE
    outputs = root / "outputs"
    cutoff = _now_utc(now) - timedelta(days=args.older_than)
    do_sessions = not args.outputs_only
    do_outputs = not args.sessions_only
    failures = []
    notes = []

    # ---- discover
    sessions = []
    if do_sessions:
        try:
            prefix = _read_prefix(root / "harness.toml")
            if client is None:
                client = _make_client()
        except Exception as exc:
            msg = f"cannot start the sessions part: {_one_line(exc) or type(exc).__name__}"
            failures.append(msg)
            print(f"cleanup: {msg}", file=sys.stderr)
        else:
            sessions = _find_sessions(client, prefix, cutoff, failures)
    folders = _find_folders(outputs, cutoff.timestamp(), root, failures, notes) if do_outputs else []

    for line in notes:
        print(line)
    days_txt = _fmt_days(args.older_than)

    # ---- dry run
    if not args.apply:
        for s in sessions:
            created = _fmt_dt(_to_utc_datetime(s.created_at))
            print(f"would archive {s.id}  created {created}  {_one_line(s.title)}")
        for path, mtime in folders:
            when = _fmt_dt(datetime.fromtimestamp(mtime, timezone.utc))
            print(f"would remove {_rel(path, root)}/  modified {when}")
        print(f"Dry run: would archive {len(sessions)} session(s) and remove "
              f"{len(folders)} folder(s) older than {days_txt} days. "
              "Nothing was changed; add --apply to do it.")
        _print_failures(failures)
        return 1 if failures else 0

    # ---- apply
    archived = skipped = removed = 0
    for s in sessions:
        title = _one_line(s.title)
        try:
            # Re-check right before archiving: a running session must never be
            # touched (the API refuses to archive a running session anyway).
            # sessions.retrieve is the same call run.py uses; see also
            # https://platform.claude.com/docs/en/managed-agents/session-operations
            fresh = client.beta.sessions.retrieve(s.id)
            status = getattr(fresh, "status", None)
            if status not in ARCHIVABLE or getattr(fresh, "archived_at", None):
                shown = status if status not in ARCHIVABLE else "archived"
                print(f"skipped {s.id}: now {shown}")
                skipped += 1
                continue
            # Archive only (history is kept); sessions.delete is permanent and is never called.
            # https://platform.claude.com/docs/en/api/python/beta/sessions/archive
            client.beta.sessions.archive(s.id)
        except Exception as exc:
            msg = f"FAILED to archive {s.id}: {_one_line(exc) or type(exc).__name__}"
            failures.append(msg)
            print(msg)
            continue
        archived += 1
        print(f"archived {s.id}  {title}")
    for path, _mtime in folders:
        rel = _rel(path, root)
        try:
            _remove_folder(path, outputs)
        except Exception as exc:
            msg = f"FAILED to remove {rel}/: {_one_line(exc) or type(exc).__name__}"
            failures.append(msg)
            print(msg)
            continue
        removed += 1
        print(f"removed {rel}/")
    extra = f"; {skipped} skipped" if skipped else ""
    fail_txt = f"; {len(failures)} failed" if failures else ""
    print(f"Archived {archived} of {len(sessions)} session(s), removed {removed} of "
          f"{len(folders)} folder(s){extra}{fail_txt}. (older than {days_txt} days)")
    _print_failures(failures)
    return 1 if failures else 0


def _cli():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except (AttributeError, ValueError):
            pass
    try:
        code = main()
        sys.stdout.flush()
    except OSError as exc:
        # Closed pipe (e.g. "| head"): BrokenPipeError on POSIX, OSError EINVAL
        # without a filename on Windows.  Anything else is a real error.
        if not (isinstance(exc, BrokenPipeError)
                or (exc.errno == errno.EINVAL and exc.filename is None)):
            raise
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())  # so the shutdown flush cannot fail
        except (OSError, ValueError):
            pass
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    _cli()
