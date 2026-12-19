"""Run one task through the multi-agent team (data plane).

    python run.py "Build X, have it reviewed, and write a summary"
    python run.py --file task.md
    python run.py --unattended "..."      # deny every call that needs a human decision
    python run.py --resume SESSION_ID --add-cents 150   # continue a session that hit its budget

Creates one session on the lead agent with a hard budget, streams the team's
activity, asks you about tool calls the server pauses for approval, then
downloads everything the agents wrote to /mnt/session/outputs/.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import zipfile
from pathlib import Path

import anthropic

HERE = Path(__file__).parent
STATE = HERE / "state.json"
CONFIG = HERE / "harness.toml"
# Measured: the Lead's first turn (planning on Opus) cost $0.33 on its own, and a cap never stops a running request.
MIN_SENSIBLE_BUDGET_CENTS = 50
LOCAL_TEST_TIMEOUT = 600  # seconds per test suite
MAX_FEEDBACK_CHARS = 6000  # per failing suite, sent back to the Lead in a fix round
MAX_ATTACH_FILES = 500  # the Managed Agents limit of mounted files per session
SKIP_DIRS = {"__pycache__", "node_modules", "venv"}  # plus any name starting with "." (.git, .venv, .env)
UPLOADS = "/mnt/session/uploads"
MAX_LISTED_ATTACHMENTS = 50
TOOL_USE_EVENTS ={"agent.tool_use", "agent.mcp_tool_use", "agent.custom_tool_use"}
CONSOLE = "https://platform.claude.com/workspaces/default/agents/sessions/{}"  # swap 'default' for your workspace ID if needed


def text_of(content) -> str:
    return "".join(getattr(b, "text", "") for b in (content or []))


def short(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def logged_ids(log_path: Path) -> set[str]:
    """Event ids already in a session's log, so a resumed run doesn't log them twice."""
    ids: set[str] = set()
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            try:
                ids.add(json.loads(line)["id"])
            except (ValueError, KeyError, TypeError):
                continue
    return ids


def raise_budget(client, session_id: str, add_cents: int) -> int:
    """Set a session's budget to what it has spent plus add_cents; returns the new cap in cents."""
    if add_cents <= 0:
        sys.exit("--add-cents must be more than 0.")
    usage = client.beta.sessions.retrieve(session_id).usage
    spent = int(usage.list_cost.amount) if usage and usage.list_cost else 0
    cap = spent + add_cents
    client.beta.sessions.update(session_id, budget={"type": "limit",
                                                    "max_list_cost": {"amount": str(cap), "currency": "USD"}})
    return cap


PACKAGE_ONLY = ("The budget is used up. Do no more work: only run the packaging command from step 6 of your "
                "instructions so bundle.zip holds the outputs as they are now, then stop with one line saying "
                "what is unfinished.")


def package_after_budget(client, runner, reserve_cents: int) -> int | None:
    """After a budget stop, spend a small declared reserve so the Lead packages bundle.zip and the
    download keeps its folders. Returns the new cap in cents, or None if nothing was done."""
    if runner.outcome != "budget_reached" or reserve_cents <= 0:
        return None
    cap = raise_budget(client, runner.sid, reserve_cents)
    print(f"\nBudget reached. Spending the packaging reserve (up to ${reserve_cents / 100:.2f}, "
          f"[session].package_reserve_cents) so the outputs keep their folders.")
    runner.outcome = None
    runner.follow({"type": "user.message", "content": [{"type": "text", "text": PACKAGE_ONLY}]})
    return cap


def fresh_dir(base: Path) -> Path:
    """base if unused, else base-resume1, base-resume2, ... (a resumed run never mixes with earlier files)."""
    if not base.exists():
        return base
    n = 1
    while (candidate := base.with_name(f"{base.name}-resume{n}")).exists():
        n += 1
    return candidate


class Runner:
    def __init__(self, client: anthropic.Anthropic, session_id: str, unattended: bool, log_path: Path):
        self.client = client
        self.sid = session_id
        self.unattended = unattended
        self.seen: set[str] = logged_ids(log_path)  # a resumed session's log already holds these
        self.log = log_path.open("a", encoding="utf-8")
        self.answered: set[str] = set()
        self.open_runs: set[str] = set()
        self.thread_names: dict[str, str] = {}  # session_thread_id -> agent name, for approval prompts
        self.outcome: str | None = None  # "done" | "budget_reached" | "retries_exhausted" | "terminated"

    # -- human-in-the-loop -------------------------------------------------
    def decide(self, event) -> None:
        if event.id in self.answered:
            return
        thread = getattr(event, "session_thread_id", None)
        who = self.thread_names.get(thread, thread) if thread else "lead"
        print(f"\n  ⚠ APPROVAL NEEDED  [{who}] {event.name}: {short(json.dumps(event.input), 500)}")
        if self.unattended:
            allow = False
            print("    --unattended: denied")
        else:
            allow = input("    Allow this call? [y/N] ").strip().lower() == "y"
        confirmation = {"type": "user.tool_confirmation", "tool_use_id": event.id,
                        "result": "allow" if allow else "deny"}
        if not allow:
            confirmation["deny_message"] = "Denied by the operator. Find another way or report that you could not do it."
        try:
            self.client.beta.sessions.events.send(self.sid, events=[confirmation])
        except anthropic.BadRequestError as error:  # e.g. the call's thread was already closed
            print(f"    answer refused: {error.message}")
        self.answered.add(event.id)

    # -- event handling ------------------------------------------------------
    def handle(self, event) -> None:
        if event.id in self.seen:
            return
        self.seen.add(event.id)
        self.log.write(event.model_dump_json() + "\n")
        self.log.flush()

        match event.type:
            case "agent.message":
                print(f"\n[lead] {text_of(event.content)}")
            case "session.thread_created":
                self.thread_names[event.session_thread_id] = event.agent_name
                print(f"  + thread {event.agent_name}")
            case "agent.thread_message_sent":
                print(f"  → {event.to_agent_name}: {short(text_of(event.content))}")
            case "agent.thread_message_received":
                print(f"  ← {event.from_agent_name}: {short(text_of(event.content))}")
            case "session.thread_status_terminated":
                print(f"  - thread {event.agent_name} finished")
            case "workflow_run.created":
                self.open_runs.add(event.workflow_run_id)
                print(f"  ▶ workflow run '{event.name}' ({len(event.phases)} phases)")
            case "workflow_run.phase_started":
                print(f"    phase {event.workflow_run_phase_id} started")
            case "workflow_run.error":
                print(f"  ✖ workflow error: {event.error.type}: {event.error.message}")
            case "workflow_run.status_ended":
                self.open_runs.discard(event.workflow_run_id)
                print(f"  ■ workflow run ended: {event.result.type}")
            case "user.tool_confirmation":
                self.answered.add(event.tool_use_id)
            case t if t in TOOL_USE_EVENTS:
                if getattr(event, "evaluated_permission", None) == "ask":
                    self.decide(event)
            case "session.error":
                print(f"  ✖ session error: {short(str(getattr(event, 'error', event)))}")
            case "session.status_idle":
                reason = event.stop_reason.type
                if reason == "end_turn" and not self.open_runs:
                    self.outcome = "done"
                elif reason in ("budget_reached", "retries_exhausted"):
                    self.outcome = reason
                # requires_action or an end_turn with runs still open: keep waiting.
            case "session.status_terminated":
                self.outcome = "terminated"

    # -- stream with reconnect -------------------------------------------------
    def follow(self, first_message: dict | None) -> None:
        while self.outcome is None:
            try:
                with self.client.beta.sessions.events.stream(self.sid) as stream:
                    if first_message is not None:  # stream-first, then send
                        self.client.beta.sessions.events.send(self.sid, events=[first_message])
                        first_message = None
                    else:  # reconnect: replay history we missed (handle() skips seen IDs)
                        history = list(self.client.beta.sessions.events.list(self.sid))
                        self.answered |= {e.tool_use_id for e in history if e.type == "user.tool_confirmation"}
                        for event in history:
                            self.handle(event)
                            if self.outcome:
                                return
                    for event in stream:
                        self.handle(event)
                        if self.outcome:
                            return
            except anthropic.APIConnectionError as error:
                print(f"  (stream dropped: {error}; reconnecting)")
            except anthropic.APIStatusError as error:
                if error.status_code < 500 and error.status_code not in (408, 409, 429):
                    raise
                print(f"  (stream error {error.status_code}; reconnecting)")
            time.sleep(1)


def collect_attachments(paths: list[Path]) -> list[tuple[Path, str]]:
    """Map each --attach path to (local file, mount path). A file mounts as /<name>; a folder
    as /<folder>/<relative path>, skipping hidden and cache folders. Stops on any problem
    before anything is uploaded."""
    items: list[tuple[Path, str]] = []
    for path in paths:
        if not path.exists():
            sys.exit(f"--attach: {path} not found.")
        if path.is_file():
            items.append((path, f"/{path.name}"))
            continue
        for file in sorted(p for p in path.rglob("*") if p.is_file()):
            rel = file.relative_to(path)
            if any(part.startswith(".") or part in SKIP_DIRS for part in rel.parts):
                continue
            items.append((file, f"/{path.name}/{rel.as_posix()}"))
    mounts = [m for _, m in items]
    if len(set(mounts)) != len(mounts):
        dup = next(m for m in mounts if mounts.count(m) > 1)
        sys.exit(f"--attach: two files would mount at the same name, {dup}. Rename one or attach its folder.")
    if len(items) > MAX_ATTACH_FILES:
        sys.exit(f"--attach: {len(items)} files; a session takes at most {MAX_ATTACH_FILES}.")
    return items


def upload_attachments(client: anthropic.Anthropic, items: list[tuple[Path, str]]) -> tuple[list[dict], list[str]]:
    """Upload each file and return the session's read-only file resources and the uploaded ids."""
    resources, ids = [], []
    for path, mount in items:
        uploaded = client.files.upload(file=path)
        ids.append(uploaded.id)
        resources.append({"type": "file", "file_id": uploaded.id, "mount_path": mount})
    return resources, ids


def attachment_note(items: list[tuple[Path, str]]) -> str:
    """Added to the task, so the agents know the files exist and where."""
    lines = [f"- {UPLOADS}{m}" for _, m in items[:MAX_LISTED_ATTACHMENTS]]
    if len(items) > MAX_LISTED_ATTACHMENTS:
        lines.append(f"- ... and {len(items) - MAX_LISTED_ATTACHMENTS} more under {UPLOADS}")
    return (f"\n\nAttached files (read-only copies, under {UPLOADS}). Use them as your sources "
            "and cite the file path for every claim you take from them:\n" + "\n".join(lines))


def delete_uploads(client: anthropic.Anthropic, ids: list[str]) -> None:
    """The session keeps its own copies; the uploaded originals would otherwise stay in storage."""
    for file_id in ids:
        try:
            client.files.delete(file_id)
        except anthropic.APIError as error:
            print(f"  (could not delete uploaded file {file_id}: {error})")


def log_thread_events(client, session_id: str, log, seen: set) -> list[tuple[str, object]]:
    """The session stream carries only the Lead's thread. Fetch every agent's thread and append the
    events not logged yet, tagged with the agent's name, so the local log holds the whole team."""
    new = []
    for thread in client.beta.sessions.threads.list(session_id):
        name = thread.agent.name
        for event in client.beta.sessions.threads.events.list(thread.id, session_id=session_id):
            if event.id in seen:
                continue
            seen.add(event.id)
            log.write(json.dumps({**event.to_dict(), "harness_agent": name}, default=str) + "\n")
            new.append((name, event))
    log.flush()
    return new


def tool_summary(items: list[tuple[str, object]]) -> list[str]:
    """One line per agent: each tool's call count, and the error codes its failed calls returned."""
    tool_of, calls, errors = {}, {}, {}
    for agent, event in items:
        if event.type in TOOL_USE_EVENTS:
            tool_of[event.id] = event.name
            calls.setdefault(agent, {}).setdefault(event.name, 0)
            calls[agent][event.name] += 1
        elif event.type == "agent.tool_result" and getattr(event, "is_error", False):
            text = " ".join(str(c.get("text", "")) if isinstance(c, dict) else str(getattr(c, "text", ""))
                            for c in (event.content or []))
            code = (re.search(r"error:\s*([a-z_]+)", text) or [None, "error"])[1]
            tool = tool_of.get(event.tool_use_id, "?")
            errors.setdefault(agent, {}).setdefault(tool, {}).setdefault(code, 0)
            errors[agent][tool][code] += 1
    lines = []
    for agent, tools in calls.items():
        parts = []
        for tool in sorted(tools):
            part = f"{tool} \u00d7{tools[tool]}"
            codes = errors.get(agent, {}).get(tool, {})
            if codes:
                n = sum(codes.values())
                listed = ", ".join(f"{c} \u00d7{codes[c]}" for c in sorted(codes))
                part += f" ({n} error{'s' if n > 1 else ''}: {listed})"
            parts.append(part)
        lines.append(f"{agent}: " + ", ".join(parts))
    return lines


def unpack_bundle(bundle: Path, out_dir: Path) -> list[Path]:
    """Extract bundle.zip with its folders, refusing any entry that would land outside out_dir."""
    root = out_dir.resolve()
    saved: list[Path] = []
    with zipfile.ZipFile(bundle) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = (out_dir / info.filename).resolve()
            if not target.is_relative_to(root):
                print(f"  ! skipped unsafe path in bundle: {info.filename}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
            saved.append(out_dir / info.filename)  # unresolved, so run.py can print it relative to HERE
    bundle.unlink()
    return saved


def bundle_key(f) -> tuple[str, str]:
    return f.id, str(getattr(f, "created_at", ""))


def download_outputs(client: anthropic.Anthropic, session_id: str,
                     out_dir: Path | None = None, seen: set | None = None) -> list[Path]:
    """Download /mnt/session/outputs/. The API returns bare file names (no folders), so when the
    Lead left a bundle.zip, only that is fetched and unpacked; otherwise files land flat.
    `seen` holds the bundles already downloaded: a fix round waits for a new one."""
    out_dir = out_dir or HERE / "outputs" / session_id
    seen = set() if seen is None else seen
    for attempt in range(3):  # outputs are indexed a few seconds after idle
        # Iterate the page itself, not .data: the SDK then fetches every page (20 files each).
        files = client.beta.files.list(scope_id=session_id, betas=["managed-agents-2026-04-01"])
        downloadable = [f for f in files if f.downloadable]
        bundles = sorted((f for f in downloadable if f.filename == "bundle.zip"),
                         key=lambda f: str(getattr(f, "created_at", "")))
        if downloadable and (not seen or any(bundle_key(b) not in seen for b in bundles)):
            break
        time.sleep(2 + attempt * 2)
    else:
        if not downloadable:
            return []
        print("  (no new bundle.zip appeared; using the latest one)")

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = bundles[-1] if bundles else None  # newest
    if bundle is not None:
        seen.add(bundle_key(bundle))
        path = out_dir / "bundle.zip"
        client.beta.files.download(bundle.id).write_to_file(path)
        return unpack_bundle(path, out_dir)

    print("  (no bundle.zip: folder structure is lost, files are saved flat)")
    saved: list[Path] = []
    for f in downloadable:
        name = Path(f.filename).name
        target, n = out_dir / name, 2
        while target in saved:  # same name from different folders: keep both
            target = out_dir / f"{Path(name).stem}~{n}{Path(name).suffix}"
            n += 1
        if target.name != name:
            print(f"  ! name clash: second '{name}' saved as {target.name}")
        client.beta.files.download(f.id).write_to_file(target)
        saved.append(target)
    return saved


def run_local_tests(out_dir: Path, session_id: str) -> list[dict]:
    """Run the agents' pytest suites on this machine. The sandbox is Linux; problems that only
    show up on Windows (encoding, line endings, closed pipes, shells) are only caught here.
    This executes agent-written code outside the sandbox: see [session].local_tests."""
    if importlib.util.find_spec("pytest") is None:
        print("  (pytest is not installed here, so the local tests were skipped:"
              " pip install -r requirements-dev.txt)")
        return []
    test_dirs = sorted(
        d for d in out_dir.rglob("tests")
        if d.is_dir() and (any(d.glob("test_*.py")) or any(d.glob("*_test.py")))
    )
    roots = [d.parent for d in test_dirs if not any(p.name == "tests" for p in d.parents if p != out_dir)]
    if not roots:
        return []

    # Agent-written code runs here with your rights: never hand it Anthropic credentials.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANTHROPIC_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # leave no __pycache__ in the outputs
    log_path = HERE / "logs" / f"{session_id}-local-tests.txt"
    log_path.parent.mkdir(exist_ok=True)
    results = []
    print(f"\nLocal tests (this machine, Python {sys.version.split()[0]}):")
    with log_path.open("w", encoding="utf-8") as log:
        for root in roots:
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                    cwd=root, env=env, capture_output=True, timeout=LOCAL_TEST_TIMEOUT,
                )
                text = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
                lines = [ln for ln in text.splitlines() if ln.strip()]
                summary = lines[-1].strip("= ") if lines else f"exit {proc.returncode}"
                ok = proc.returncode == 0
            except subprocess.TimeoutExpired:
                text, summary, ok = "", f"timed out after {LOCAL_TEST_TIMEOUT}s", False
            label = root.relative_to(out_dir).as_posix() if root != out_dir else "."
            print(f"  {'ok  ' if ok else 'FAIL'} {label}: {summary}")
            log.write(f"===== {label} =====\n{text}\n")
            results.append({"root": str(root), "label": label, "ok": ok, "summary": summary, "output": text})
    print(f"  full output: {log_path.relative_to(HERE)}")
    return results


def fix_message(results: list[dict]) -> str:
    """The follow-up that sends failing local tests back to the Lead."""
    parts = [
        f"I ran the tests on the target machine (Windows 11, Python {sys.version.split()[0]}) and some failed. "
        "Fix the code or the tests so they pass there and still pass here. Then run the tests again, "
        "package bundle.zip again as in step 6 of your instructions, and finish with a short report of "
        "what you changed and why. Output of the failing suites (the end of each, if long):"
    ]
    for r in results:
        if r["ok"]:
            continue
        output = r.get("output", "")
        if len(output) > MAX_FEEDBACK_CHARS:
            output = "[... start cut ...]\n" + output[-MAX_FEEDBACK_CHARS:]
        parts.append(f"===== {r['label']} =====\n{output.strip() or r['summary']}")
    return "\n\n".join(parts)


def fix_failures(runner, results: list[dict], rounds: int, retest) -> list[dict]:
    """While local tests fail, send them back to the Lead in the same session (same budget) and
    retest the new outputs: retest(n) downloads round n's outputs and returns their results."""
    for n in range(1, rounds + 1):
        if all(r["ok"] for r in results):
            break
        if runner.outcome != "done":
            print(f"  (no fix round: the session ended with {runner.outcome})")
            break
        print(f"\n--- fix round {n} of {rounds}: sending the failures back to the Lead ---")
        runner.outcome = None
        runner.follow({"type": "user.message", "content": [{"type": "text", "text": fix_message(results)}]})
        results = retest(n)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", nargs="?", help="the task, as text")
    parser.add_argument("--file", type=Path, help="read the task from a file")
    parser.add_argument("--unattended", action="store_true", help="deny calls that need approval instead of asking")
    parser.add_argument("--budget-cents", type=int, help="override [session].budget_usd_cents")
    parser.add_argument("--no-local-tests", action="store_true",
                        help="don't run the downloaded tests on this machine, for this run")
    parser.add_argument("--fix-rounds", type=int, metavar="N",
                        help="override [session].fix_rounds: times failing local tests go back to the Lead (0 = never)")
    parser.add_argument("--attach", type=Path, action="append", default=[], metavar="PATH",
                        help="upload a file or folder and mount it read-only for the agents (repeatable); "
                             "this sends its contents to Anthropic")
    parser.add_argument("--resume", metavar="SESSION_ID",
                        help="continue a session that stopped at its budget; the task, if given, is the message")
    parser.add_argument("--add-cents", type=int, metavar="N",
                        help="with --resume: budget to add on top of what the session has spent")
    args = parser.parse_args()

    task = args.file.read_text(encoding="utf-8") if args.file else args.task
    cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["session"]
    if args.resume:
        if args.add_cents is None:
            parser.error("--resume needs --add-cents N")
        if args.attach:
            parser.error("--attach can't be used with --resume: a session's files are fixed when it starts")
        resume_session(anthropic.Anthropic(), args, cfg, task)
        return
    if args.add_cents is not None:
        parser.error("--add-cents is only for --resume")
    if not task:
        parser.error("give a task, or --file")
    if not STATE.exists():
        sys.exit("state.json not found. Run `python provision.py` first.")

    state = json.loads(STATE.read_text())
    budget = args.budget_cents or cfg["budget_usd_cents"]
    if budget < MIN_SENSIBLE_BUDGET_CENTS:
        print(f"Warning: a ${budget / 100:.2f} budget can be overshot. The cap is checked before each model "
              f"request, and the request that crosses it always finishes: the Lead's first turn alone "
              f"costs about $0.30-0.40. Use at least {MIN_SENSIBLE_BUDGET_CENTS} cents for real work.\n")
    lead = state["agents"][state["lead"]]
    attachments = collect_attachments(args.attach)  # checked before anything is uploaded or spent

    client = anthropic.Anthropic()
    resources, uploaded = [], []
    if attachments:
        size_kb = sum(p.stat().st_size for p, _ in attachments) / 1024
        print(f"Uploading {len(attachments)} attached file(s), {size_kb:,.0f} KB, to Anthropic...")
        resources, uploaded = upload_attachments(client, attachments)
        task += attachment_note(attachments)
    try:
        run_session(client, args, cfg, state, lead, task, budget, resources)
    finally:
        delete_uploads(client, uploaded)


def run_session(client, args, cfg, state, lead, task: str, budget: int, resources: list[dict]) -> None:
    session = client.beta.sessions.create(
        agent={"type": "agent", "id": lead["id"], "version": lead["version"]},
        environment_id=state["environment_id"],
        title=f"{cfg.get('title_prefix', 'harness')}: {short(task, 60)}",
        async_tools={"type": "enabled"},
        budget={"type": "limit", "max_list_cost": {"amount": str(budget), "currency": "USD"}},
        **({"resources": resources} if resources else {}),
    )
    print(f"Session {session.id}  (budget ${budget / 100:.2f})")
    drive_session(client, args, cfg, session, budget, task, HERE / "outputs" / session.id)


def resume_session(client, args, cfg, task: str | None) -> None:
    """--resume: raise a paused session's budget and tell the Lead to continue."""
    session = client.beta.sessions.retrieve(args.resume)
    budget = raise_budget(client, session.id, args.add_cents)
    print(f"Resuming {session.id}  (budget raised to ${budget / 100:.2f})")
    drive_session(client, args, cfg, session, budget, task or RESUME_MESSAGE,
                  fresh_dir(HERE / "outputs" / session.id))


RESUME_MESSAGE = ("The budget ran out and has been raised. Continue the task from where you stopped, following "
                  "your instructions (review, fixes, synthesis, packaging). Do only the research a remaining "
                  "step strictly needs.")


def drive_session(client, args, cfg, session, budget: int, message: str, out_dir: Path) -> None:
    print(f"Trace:  {CONSOLE.format(session.id)}\n")
    log_path = HERE / "logs" / f"{session.id}.jsonl"
    log_path.parent.mkdir(exist_ok=True)
    runner = Runner(client, session.id, args.unattended, log_path)
    first = {"type": "user.message", "content": [{"type": "text", "text": message}]}
    try:
        runner.follow(first)
        packaged = package_after_budget(client, runner, cfg.get("package_reserve_cents", 15))
    except KeyboardInterrupt:
        print(f"\nStopped watching. The session keeps its state: {CONSOLE.format(session.id)}")
        return
    if packaged:
        budget = packaged

    seen_bundles: set = set()

    def report_and_download(out_dir: Path) -> list[Path]:
        usage = client.beta.sessions.retrieve(session.id).usage
        cost = int(usage.list_cost.amount) / 100 if usage and usage.list_cost else 0.0
        print(f"\n=== {runner.outcome}  |  list cost ${cost:.2f} of ${budget / 100:.2f}"
              f"  |  log {log_path.relative_to(HERE)}")
        if runner.outcome == "budget_reached" or packaged:
            print(f"Budget reached: the session is paused, not lost. To continue it:\n"
                  f"  python run.py --resume {session.id} --add-cents 150")
        elif runner.outcome == "retries_exhausted":
            print("The agent gave up after repeated errors. Check the trace link above.")
        try:
            summary = tool_summary(log_thread_events(client, session.id, runner.log, runner.seen))
        except anthropic.APIError as error:
            summary = [f"(could not read the agents' threads: {error})"]
        if summary:
            print("Tool calls by agent (all threads, saved to the log):")
            for line in summary:
                print(f"  {line}")
        saved = download_outputs(client, session.id, out_dir, seen_bundles)
        for path in saved:
            print(f"  output: {path.relative_to(HERE)}")
        if not saved:
            print("  (no files in /mnt/session/outputs/)")
        return saved

    saved = report_and_download(out_dir)
    if not saved or not cfg.get("local_tests", True) or args.no_local_tests:
        return
    results = run_local_tests(out_dir, out_dir.name)  # a resumed run keeps its own test log

    def retest(n: int) -> list[dict]:
        fixed = out_dir.with_name(f"{out_dir.name}-fix{n}")
        return run_local_tests(fixed, fixed.name) if report_and_download(fixed) else []

    # After a budget stop the reserve is spent: a fix round would stop at once, so none is started.
    rounds = 0 if packaged else (args.fix_rounds if args.fix_rounds is not None else cfg.get("fix_rounds", 1))
    try:
        fix_failures(runner, results, rounds, retest)
    except KeyboardInterrupt:
        print(f"\nStopped watching. The session keeps its state: {CONSOLE.format(session.id)}")


if __name__ == "__main__":
    main()
