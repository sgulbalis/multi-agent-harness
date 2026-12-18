"""Run one task through the multi-agent team (data plane).

    python run.py "Build X, have it reviewed, and write a summary"
    python run.py --file task.md
    python run.py --unattended "..."      # deny every call that needs a human decision

Creates one session on the lead agent with a hard budget, streams the team's
activity, asks you about tool calls the server pauses for approval, then
downloads everything the agents wrote to /mnt/session/outputs/.
"""

from __future__ import annotations

import argparse
import json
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
TOOL_USE_EVENTS ={"agent.tool_use", "agent.mcp_tool_use", "agent.custom_tool_use"}
CONSOLE = "https://platform.claude.com/workspaces/default/agents/sessions/{}"  # swap 'default' for your workspace ID if needed


def text_of(content) -> str:
    return "".join(getattr(b, "text", "") for b in (content or []))


def short(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


class Runner:
    def __init__(self, client: anthropic.Anthropic, session_id: str, unattended: bool, log_path: Path):
        self.client = client
        self.sid = session_id
        self.unattended = unattended
        self.log = log_path.open("a", encoding="utf-8")
        self.seen: set[str] = set()
        self.answered: set[str] = set()
        self.open_runs: set[str] = set()
        self.outcome: str | None = None  # "done" | "budget_reached" | "retries_exhausted" | "terminated"

    # -- human-in-the-loop -------------------------------------------------
    def decide(self, event) -> None:
        if event.id in self.answered:
            return
        who = getattr(event, "session_thread_id", None) or "lead"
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


def download_outputs(client: anthropic.Anthropic, session_id: str) -> list[Path]:
    """Download /mnt/session/outputs/. The API returns bare file names (no folders), so when the
    Lead left a bundle.zip, only that is fetched and unpacked; otherwise files land flat."""
    out_dir = HERE / "outputs" / session_id
    for attempt in range(3):  # outputs are indexed a few seconds after idle
        # Iterate the page itself, not .data: the SDK then fetches every page (20 files each).
        files = client.beta.files.list(scope_id=session_id, betas=["managed-agents-2026-04-01"])
        downloadable = [f for f in files if f.downloadable]
        if downloadable:
            break
        time.sleep(2 + attempt * 2)
    else:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = next((f for f in downloadable if f.filename == "bundle.zip"), None)
    if bundle is not None:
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", nargs="?", help="the task, as text")
    parser.add_argument("--file", type=Path, help="read the task from a file")
    parser.add_argument("--unattended", action="store_true", help="deny calls that need approval instead of asking")
    parser.add_argument("--budget-cents", type=int, help="override [session].budget_usd_cents")
    args = parser.parse_args()

    task = args.file.read_text(encoding="utf-8") if args.file else args.task
    if not task:
        parser.error("give a task, or --file")
    if not STATE.exists():
        sys.exit("state.json not found. Run `python provision.py` first.")

    state = json.loads(STATE.read_text())
    cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["session"]
    budget = args.budget_cents or cfg["budget_usd_cents"]
    if budget < MIN_SENSIBLE_BUDGET_CENTS:
        print(f"Warning: a ${budget / 100:.2f} budget can be overshot. The cap is checked before each model "
              f"request, and the request that crosses it always finishes: the Lead's first turn alone "
              f"costs about $0.30-0.40. Use at least {MIN_SENSIBLE_BUDGET_CENTS} cents for real work.\n")
    lead = state["agents"][state["lead"]]

    client = anthropic.Anthropic()
    session = client.beta.sessions.create(
        agent={"type": "agent", "id": lead["id"], "version": lead["version"]},
        environment_id=state["environment_id"],
        title=f"{cfg.get('title_prefix', 'harness')}: {short(task, 60)}",
        async_tools={"type": "enabled"},
        budget={"type": "limit", "max_list_cost": {"amount": str(budget), "currency": "USD"}},
    )
    print(f"Session {session.id}  (budget ${budget / 100:.2f})")
    print(f"Trace:  {CONSOLE.format(session.id)}\n")

    log_path = HERE / "logs" / f"{session.id}.jsonl"
    log_path.parent.mkdir(exist_ok=True)
    runner = Runner(client, session.id, args.unattended, log_path)
    first = {"type": "user.message", "content": [{"type": "text", "text": task}]}
    try:
        runner.follow(first)
    except KeyboardInterrupt:
        print(f"\nStopped watching. The session keeps its state: {CONSOLE.format(session.id)}")
        return

    usage = client.beta.sessions.retrieve(session.id).usage
    cost = int(usage.list_cost.amount) / 100 if usage and usage.list_cost else 0.0
    print(f"\n=== {runner.outcome}  |  list cost ${cost:.2f} of ${budget / 100:.2f}  |  log {log_path.relative_to(HERE)}")
    if runner.outcome == "budget_reached":
        print("Budget reached: the session is paused, not lost. Raise the budget in the Console"
              " (or sessions.update) to resume it.")
    elif runner.outcome == "retries_exhausted":
        print("The agent gave up after repeated errors. Check the trace link above.")

    saved = download_outputs(client, session.id)
    for path in saved:
        print(f"  output: {path.relative_to(HERE)}")
    if not saved:
        print("  (no files in /mnt/session/outputs/)")


if __name__ == "__main__":
    main()
