# Multi-agent harness (Claude Managed Agents)

An orchestrator + workers skeleton. A **Lead** (Claude Opus 5.5) plans the task, delegates the independent pieces to **workers**, checks what they report and writes the final result. Anthropic hosts the agent loop and a sandbox container for each session. All agents in a session share that container's filesystem.

```
            harness.toml ──provision.py──► Environment + Agents (stored, versioned)
                                                │  IDs in state.json
 your task ──run.py──► Session (budget cap) ──► Lead ──┬─► Builder  (Sonnet 5.5)  ×N in parallel
                                                       ├─► Reviewer (Haiku 5.5)   ×N
                                                       ├─► Researcher (Sonnet 5.5, web: 3 sites only)
                                                       ├─► copy of Lead (big sub-analyses)
                                                       └─► workflow run (dozens+ of pieces)
                       ◄── streamed events, approvals, /mnt/session/outputs/ ──┘
```

| File | Role |
|---|---|
| `harness.toml` | Everything you'd tune: models, effort, prompts, tools for each agent, workers, network, budget |
| `provision.py` | Control plane. Creates or updates the environment and agents, and writes `state.json`. Run it after each config edit, **not** per task. |
| `run.py` | Data plane. Runs one task as one budgeted session. Streams progress, asks you about risky calls, reconnects if the stream drops, logs every event to `logs/<session>.jsonl` (the live stream carries only the Lead's thread, so after each round it also fetches every other agent's thread, appends its events tagged `harness_agent`, and prints a per-agent tool summary with error codes such as `url_not_allowed`) and downloads the outputs to `outputs/<session>/`. |

## Setup

```powershell
python -m venv $HOME\.venvs\harness
```
```powershell
& $HOME\.venvs\harness\Scripts\Activate.ps1
```
```powershell
pip install -r requirements.txt
```

**Credentials.** The preferred route is the browser sign-in `ant auth login`. It uses a Claude Console account, which is separate from claude.ai, and creates no API key. The `ant` CLI isn't installed on this machine yet. See https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart. Otherwise, create an API key in the Console and set `$env:ANTHROPIC_API_KEY` yourself.
Note: if Claude Code later warns that its own `/login` is expiring or has ended, run `/login` before you go on. Otherwise Claude Code may switch to the Console sign-in without asking and bill the conversation to that organization.

## Use

```powershell
python provision.py
```
```powershell
python run.py "Write three small Python utilities (slugify, parse_duration, chunk_list) with pytest tests, have each one reviewed, fix what the review finds, and put the code plus a SUMMARY.md in /mnt/session/outputs/"
```

Useful flags: `--file task.md`, `--budget-cents 1000`, `--unattended` (denies every call that needs approval instead of asking you), `--no-local-tests`, `--fix-rounds N`, `--attach PATH` and `--resume SESSION_ID --add-cents N` (see below).

**Attaching your files.** `--attach PATH` uploads a file or a whole folder and mounts it read-only for the agents under `/mnt/session/uploads/` (`--attach pack.json` → `/mnt/session/uploads/pack.json`; `--attach notes` → `/mnt/session/uploads/notes/...`, folders kept). Repeat it for more paths. Hidden files and folders (`.git`, `.env`, `.venv`) and `__pycache__`, `node_modules` and `venv` are skipped, and a session takes at most 500 files. `run.py` adds the list of attached paths to the task, with an instruction to cite the file path for every claim taken from them, and deletes the uploaded originals when it finishes (the session keeps its own copies). **Attaching sends the contents to Anthropic**, where they stay with the session until it is deleted: keep sensitive material out.

```
python run.py --attach pack.json "Check every card in pack.json for a missing source reference and list what is missing."
```

**Local tests after each run.** The agents test in a Linux sandbox, but you run the results on Windows. So after downloading, `run.py` finds every `tests/` folder in the outputs, runs pytest there on this machine, and prints one line per project (`ok` or `FAIL`, with pytest's summary). The full output goes to `logs/<session>-local-tests.txt`. This step needs pytest (`pip install -r requirements-dev.txt`) and leaves no cache folders in the outputs. **It runs agent-written code outside the sandbox, with your user's rights:** for tasks that feed the agents untrusted content (web pages, other people's files), pass `--no-local-tests` or set `local_tests = false` in `harness.toml`.

**Fix rounds.** If a local test fails, `run.py` sends the failing output (the last 6,000 characters of each failing suite) back to the Lead in the same session. The Lead fixes it, packs a new `bundle.zip`, and `run.py` downloads that into `outputs/<session>-fix1/` and tests it again. `fix_rounds = 1` in `harness.toml` allows one round; `--fix-rounds N` overrides it for a run, and `0` turns it off. Rounds share the session budget, and none starts if the session ended for another reason (such as the budget).

**When the budget runs out.** The session pauses; it is not lost. `run.py` first spends a small reserve (`package_reserve_cents = 15` in `harness.toml`, 0 to turn it off) asking the Lead only to pack `bundle.zip`, so the download keeps its folders. To continue the work later, `python run.py --resume SESSION_ID --add-cents 150` raises that session's budget to what it has spent plus 150 cents and tells the Lead to carry on; text given with it is sent as the message instead. The new outputs go to `outputs/<session>-resume1/`, and events already in the session's log aren't logged twice. `--attach` can't be combined with `--resume`.

**Outputs keep their folders.** The Files API returns file names without their folders, so the Lead's last step packs `/mnt/session/outputs/` into `bundle.zip`. `run.py` downloads just that zip and unpacks it, folders included, into `outputs/<session>/`, skipping any path that would land outside that folder. If no bundle is there, files are saved flat, and any duplicate name is saved as `name~2.ext` instead of being overwritten.

## Tests

`tests/` checks the harness's own code offline, with no API calls and no cost. It covers how `run.py` downloads outputs: the bundle, unsafe paths, name clashes, and file lists spread over several pages. It also covers the Lead's packaging command as written in `harness.toml`.

```powershell
pip install -r requirements-dev.txt
```
```powershell
python -m pytest tests
```

## Cleaning up

`cleanup.py` archives old harness sessions in the Console and removes old run folders from `outputs/`. It is a **dry run by default**: it lists what it would do, prints a one-line total and changes nothing. Add `--apply` to actually do it.

- **Sessions:** it archives sessions whose title starts with `[session].title_prefix` from `harness.toml` followed by `": "` (today `harness: `), whose status is idle or terminated, and that were created more than `--older-than` days ago. A running (or rescheduling) session is never touched, and each session's status is checked again just before it is archived. Sessions are only ever **archived, never deleted**: archiving keeps their history.
- **Outputs:** it removes folders directly inside `outputs/` (`outputs/<session_id>/` and `outputs/<session_id>-fix<N>/`) whose own modification time is more than `--older-than` days ago. Plain files in `outputs/`, symlinks and junctions are skipped. `logs/`, `state.json`, `harness.toml` and everything outside `outputs/` are never touched.

Paths are taken from the folder `cleanup.py` is in, so you can run it from any directory. The sessions part needs `ANTHROPIC_API_KEY`, like `run.py`; `--outputs-only` does not.

The dry runs below were checked on Windows 11 against a real account; `--apply` has not been run yet (untested):

```powershell
python cleanup.py                       # dry run: show what is older than 7 days
python cleanup.py --apply               # archive those sessions and remove those folders
python cleanup.py --older-than 30       # change the age cutoff (days; decimals allowed)
python cleanup.py --sessions-only       # only the Console sessions
python cleanup.py --outputs-only        # only the local outputs/ folders (no API key needed)
python cleanup.py --outputs-only --older-than 14 --apply
```

With `--apply` it prints one line per action (`archived ...`, `removed ...`, `skipped ...`, `FAILED ...`) and then a total. A failed archive or removal does not stop the run: the failures are listed again at the end, and the exit status is 1. The exit status is 0 when everything worked and 2 for a usage error. Its tests are in `tests/test_cleanup.py` (offline, fake client).

## Customising

- **Add a specialist:** add another `[[workers]]` block (name, description, model, effort, tools, system), then re-run `provision.py`. The Lead picks workers by their **name and description**, so write those for the Lead to read.
- **Web access:** only the **Researcher** has web tools (`web_search`, `web_fetch`), restricted to `platform.claude.com`, `docs.python.org` and `pypi.org` by `allowed_domains` under `[workers.tool_settings.<tool>]`. The Lead asks it when a task depends on current facts and passes on its cited answers, never raw pages. To change the sites, edit both tool lists **and** `[environment].allowed_hosts`: under `limited` networking every allowed domain must also be an allowed host (exact, or `*.example.com` for subdomains), and `provision.py` refuses a mismatch before calling the API. Note that `allowed_hosts` opens the whole sandbox to those hosts, not only the web tools. `provision.py` now updates the environment's networking in place when `[environment]` changes.
- **Change the delegation style:** edit the Lead's `system` prompt. That's where it learns what to delegate, to whom, and what to keep for itself.
- **Shared rules:** text that several agents need (today, the Windows rules for UTF-8, `\n` line endings and closed pipes) lives once in `[shared]`. Any `system` prompt includes it with a placeholder like `{{platform_rules}}`, which `provision.py` fills in. An unknown placeholder stops provisioning with an error.

## What's on, and what it costs

- **Built on Claude Managed Agents** (beta). Billing is tokens plus session runtime ($0.08/hour of activity). Session history is kept until you delete it.
- **Hard budget per run:** `[session].budget_usd_cents` (default $5.00). This covers every thread and workflow run. At the cap the session **pauses**; it is not lost. Resume it with `run.py --resume` (see "When the budget runs out"). The cap is checked before each model request, and the request that crosses it always finishes, so a run can go past the cap: a test with a $0.10 cap ended at $0.33 after the Lead's first turn. `run.py` warns below 50 cents.
- **Dynamic workflows are ON** for the Lead. With dozens of pieces (many files, items or sources), the Lead can start a background *workflow run* that puts Builders/Reviewers on each piece in phases, without batching. Every agent in a run uses tokens, so the budget above matters. To turn workflows off, set `workflows = false` under `[lead]` and re-run `provision.py`.
- **Async tools are ON** for each session. Agents keep working while their tool calls run. This can push spend slightly past the budget. To turn them off, remove `async_tools` in `run.py`.
- **Tool permissions:** each agent gets only the tools listed for it, under the `auto` policy. The server runs, denies or pauses each call. Paused calls come to you as `Allow this call? [y/N]`, which is your human-in-the-loop gate. An approval covers only that one call.
- **Limits:** one level of delegation (workers can't delegate), at most 25 worker threads per session, and up to 19 workers in the roster.
