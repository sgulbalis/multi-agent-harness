"""Create or update the harness's environment and agents from harness.toml.

Control plane only: run this once, and again whenever you edit harness.toml.
IDs are stored in state.json; run.py reads them. Never call this per task.

    python provision.py            # create missing resources, update existing agents
    python provision.py --dry-run  # print the agent payloads, call nothing
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

import anthropic

HERE = Path(__file__).parent
CONFIG = HERE / "harness.toml"
STATE = HERE / "state.json"
TOOL_NAMES = {"bash", "read", "write", "edit", "glob", "grep", "web_fetch", "web_search"}
# Per-tool settings that harness.toml may set under [<agent>.tool_settings.<tool>].
TOOL_SETTINGS = {
    "web_search": {"allowed_domains", "blocked_domains", "user_location"},
    "web_fetch": {"allowed_domains", "blocked_domains", "max_content_tokens"},
}


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"agents": {}}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=2))


def toolset(enabled: list[str], settings: dict | None = None) -> list[dict]:
    unknown = set(enabled) - TOOL_NAMES
    if unknown:
        sys.exit(f"Unknown tool name(s) in harness.toml: {sorted(unknown)}")
    settings = settings or {}
    for tool, values in settings.items():
        if tool not in enabled:
            sys.exit(f"tool_settings.{tool} is set, but {tool} is not in its tools list.")
        bad = set(values) - TOOL_SETTINGS.get(tool, set())
        if bad:
            sys.exit(f"Unknown setting(s) for {tool} in harness.toml: {sorted(bad)}")
    return [{
        "type": "agent_toolset_20260401",
        # Everything off unless listed; the server evaluates each call ("auto")
        # and may pause one for a human decision, which run.py asks you about.
        "default_config": {"enabled": False, "permission_policy": {"type": "auto"}},
        "configs": [{"name": n, "enabled": True, **settings.get(n, {})} for n in enabled],
    }]


def networking_config(env_cfg: dict) -> dict:
    networking: dict = {"type": env_cfg.get("networking", "limited")}
    if networking["type"] == "limited":
        networking |= {
            "allow_package_managers": env_cfg.get("allow_package_managers", False),
            "allowed_hosts": env_cfg.get("allowed_hosts", []),
        }
    return networking


def host_covers(host: str, domain: str) -> bool:
    """An allowed_hosts entry matches one exact host, or every subdomain when it starts with *."""
    if host.startswith("*."):
        return domain.endswith(host[1:])
    return domain == host


def check_web_hosts(agents: list[dict], env_cfg: dict) -> None:
    """Under limited networking, the API refuses to start a session if a web tool's allowed_domains
    names a host outside the environment's allowed_hosts. Catch that here, with a clear message."""
    if env_cfg.get("networking", "limited") != "limited":
        return
    hosts = env_cfg.get("allowed_hosts", [])
    for agent in agents:
        for tool, values in agent.get("tool_settings", {}).items():
            for domain in values.get("allowed_domains", []):
                if not any(host_covers(h, domain) for h in hosts):
                    sys.exit(f"{agent['name']}: {tool} allows {domain}, but [environment].allowed_hosts "
                             f"does not cover it. Add \"{domain}\" to allowed_hosts.")


def fill_shared(text: str, shared: dict) -> str:
    """Replace each {{key}} with [shared].key, so shared rules are written once in harness.toml."""
    for key, value in shared.items():
        text = text.replace("{{" + key + "}}", value.strip())
    leftover = re.findall(r"\{\{(\w+)\}\}", text)
    if leftover:
        sys.exit(f"Placeholder(s) with no [shared] entry in harness.toml: {sorted(set(leftover))}")
    return text


def agent_payload(spec: dict, shared: dict) -> dict:
    return {
        "name": spec["name"],
        "description": spec["description"].strip(),
        "model": {"id": spec["model"], "effort": spec.get("effort", "high")},
        "system": fill_shared(spec["system"].strip(), shared),
        "tools": toolset(spec.get("tools", []), spec.get("tool_settings")),
    }


def lead_payload(spec: dict, shared: dict, worker_ids: list[str]) -> dict:
    payload = agent_payload(spec, shared)
    workflows = (
        {"type": "enabled", "predefined_agents": worker_ids, "inline_agents": {"type": "disabled"}}
        if spec.get("workflows", True)
        else {"type": "disabled"}
    )
    payload["multiagent"] = {
        "type": "multiagent_20261001",
        "subagents": {
            "type": "enabled",
            # Workers by ID, plus copies of the lead for sub-analyses needing its full capability.
            "predefined_agents": [*worker_ids, {"type": "self"}],
            "inline_agents": {"type": "disabled"},
        },
        "workflows": workflows,
    }
    return payload


def upsert_agent(client: anthropic.Anthropic, state: dict, payload: dict) -> str:
    name = payload["name"]
    known = state["agents"].get(name)
    if known:
        # This script owns these agents, so update unconditionally (no version check).
        agent = client.beta.agents.update(known["id"], **payload)
        verb = "updated"
    else:
        agent = client.beta.agents.create(**payload)
        verb = "created"
    state["agents"][name] = {"id": agent.id, "version": agent.version}
    save_state(state)
    print(f"  {verb:8} {name:<20} {agent.id}  v{agent.version}")
    return agent.id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print payloads without calling the API")
    args = parser.parse_args()

    cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    workers, lead, shared = cfg.get("workers", []), cfg["lead"], cfg.get("shared", {})
    names = [w["name"] for w in workers] + [lead["name"]]
    if len(names) != len(set(names)) or "self" in names:
        sys.exit("Agent names must be unique and must not be 'self'.")
    if len(workers) > 19:
        sys.exit("At most 19 workers (the roster holds 20 entries including the lead's 'self').")
    env_cfg = cfg["environment"]
    check_web_hosts([*workers, lead], env_cfg)

    if args.dry_run:
        for w in workers:
            print(json.dumps(agent_payload(w, shared), indent=2))
        print(json.dumps(lead_payload(lead, shared, [f"<id of {w['name']}>" for w in workers]), indent=2))
        return

    client = anthropic.Anthropic()
    state = load_state()

    networking = networking_config(env_cfg)
    if "environment_id" not in state:
        env = client.beta.environments.create(
            name=env_cfg["name"], config={"type": "cloud", "networking": networking}
        )
        state["environment_id"] = env.id
        save_state(state)
        print(f"  created  environment          {env.id}")
    else:
        env_id = state["environment_id"]
        current = client.beta.environments.retrieve(env_id).config.networking.model_dump()
        if any(current.get(k) != v for k, v in networking.items()):
            client.beta.environments.update(env_id, config={"type": "cloud", "networking": networking})
            print(f"  updated  environment          {env_id}  (networking)")
        else:
            print(f"  reusing  environment          {env_id}")

    # Workers first: the lead's roster references their IDs.
    worker_ids = [upsert_agent(client, state, agent_payload(w, shared)) for w in workers]
    state["lead"] = lead["name"]
    upsert_agent(client, state, lead_payload(lead, shared, worker_ids))

    # Drop agents removed from the config from state (they stay in your org, unused).
    for stale in set(state["agents"]) - set(names):
        print(f"  dropped  {stale} from state.json (agent not deleted)")
        del state["agents"][stale]
    save_state(state)
    print("Done. Run: python run.py \"<your task>\"")


if __name__ == "__main__":
    main()
