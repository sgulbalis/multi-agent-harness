"""Offline tests for provision.py's tool settings: per-tool web restrictions (allowed_domains and
friends) reach the agent payload, and the environment's allowed_hosts must cover every allowed
domain under limited networking, as the API requires at session start."""

import importlib.util
import tomllib
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("provision", HARNESS / "provision.py")
provision = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(provision)

DOMAINS = ["platform.claude.com", "docs.python.org", "pypi.org"]


def configs_by_name(tools):
    return {c["name"]: c for c in tools[0]["configs"]}


# --- tool settings in the payload ---------------------------------------------------------

def test_settings_land_on_their_tool():
    tools = provision.toolset(["web_search", "web_fetch"], {
        "web_search": {"allowed_domains": DOMAINS},
        "web_fetch": {"allowed_domains": DOMAINS, "max_content_tokens": 50000},
    })
    cfg = configs_by_name(tools)
    assert cfg["web_search"] == {"name": "web_search", "enabled": True, "allowed_domains": DOMAINS}
    assert cfg["web_fetch"]["max_content_tokens"] == 50000
    assert tools[0]["default_config"]["enabled"] is False  # everything else stays off


def test_no_settings_keeps_the_old_payload():
    assert configs_by_name(provision.toolset(["read"])) == {"read": {"name": "read", "enabled": True}}


def test_settings_for_a_tool_that_is_not_enabled_are_refused():
    with pytest.raises(SystemExit, match="not in its tools"):
        provision.toolset(["web_search"], {"web_fetch": {"allowed_domains": DOMAINS}})


def test_unknown_setting_is_refused():
    with pytest.raises(SystemExit, match="Unknown setting"):
        provision.toolset(["web_search"], {"web_search": {"allowed_domain": DOMAINS}})


def test_agent_payload_passes_tool_settings():
    spec = {"name": "R", "description": "d", "model": "m", "system": "s",
            "tools": ["web_search"], "tool_settings": {"web_search": {"allowed_domains": DOMAINS}}}
    assert configs_by_name(provision.agent_payload(spec, {})["tools"])["web_search"]["allowed_domains"] == DOMAINS


# --- allowed domains must be inside allowed_hosts -----------------------------------------

def researcher(domains):
    return [{"name": "Researcher", "tools": ["web_search"],
             "tool_settings": {"web_search": {"allowed_domains": domains}}}]


def test_domains_outside_allowed_hosts_are_refused_under_limited_networking():
    env = {"networking": "limited", "allowed_hosts": ["pypi.org"]}
    with pytest.raises(SystemExit, match="docs.python.org"):
        provision.check_web_hosts(researcher(["pypi.org", "docs.python.org"]), env)


def test_exact_hosts_and_star_wildcards_cover_domains():
    env = {"networking": "limited", "allowed_hosts": ["pypi.org", "*.python.org"]}
    provision.check_web_hosts(researcher(["pypi.org", "docs.python.org"]), env)


def test_a_bare_host_does_not_cover_a_subdomain_domain():
    env = {"networking": "limited", "allowed_hosts": ["python.org"]}
    with pytest.raises(SystemExit):
        provision.check_web_hosts(researcher(["docs.python.org"]), env)


def test_unrestricted_networking_needs_no_hosts():
    provision.check_web_hosts(researcher(["docs.python.org"]), {"networking": "unrestricted"})


def test_networking_config_matches_the_toml():
    env = {"networking": "limited", "allow_package_managers": True, "allowed_hosts": DOMAINS}
    assert provision.networking_config(env) == {
        "type": "limited", "allow_package_managers": True, "allowed_hosts": DOMAINS}
    assert provision.networking_config({"networking": "unrestricted"}) == {"type": "unrestricted"}


# --- the real harness.toml -----------------------------------------------------------------

def test_the_researcher_is_the_only_agent_with_web_tools_and_its_domains_fit():
    cfg = tomllib.loads((HARNESS / "harness.toml").read_text(encoding="utf-8"))
    agents = [cfg["lead"], *cfg["workers"]]
    web = {a["name"] for a in agents if {"web_search", "web_fetch"} & set(a.get("tools", []))}
    assert web == {"Researcher"}
    researcher_spec = next(a for a in cfg["workers"] if a["name"] == "Researcher")
    assert set(researcher_spec["tools"]) == {"web_search", "web_fetch"}
    for tool in ("web_search", "web_fetch"):
        assert researcher_spec["tool_settings"][tool]["allowed_domains"] == DOMAINS
    provision.check_web_hosts(cfg["workers"], cfg["environment"])  # must not exit
    provision.toolset(researcher_spec["tools"], researcher_spec["tool_settings"])  # must not exit
