"""
capability_team.py
------------------
Demo team for the 4th tab: shows OFF SDK capabilities live.

  * MCP integration  : an IN-PROCESS MCP server exposes two custom tools the
                       agent can call (coding-standards lookup + ticket fetch).
                       No external server, no creds - works on stage.
  * Skills           : loads a real project skill from .claude/skills/ via
                       setting_sources, and the agent invokes it autonomously.

A single lead agent runs a release-readiness assessment, and to do it well it
(a) calls the MCP tools for context and (b) invokes the release-readiness
checklist Skill for the house rubric.

Exposes run_capability(diff_text, skills_dir) as an async generator of UI events.

NOTE: in-process MCP server API names can vary slightly across SDK versions.
We import defensively and degrade gracefully if a symbol isn't present.
"""

from __future__ import annotations

import os
from typing import AsyncIterator

from claude_agent_sdk import (
    query, ClaudeAgentOptions,
    AssistantMessage, SystemMessage, ResultMessage,
    TextBlock, ToolUseBlock,
)

# --- in-process MCP server (custom tools) -------------------------------------
# The decorator + server-factory names have been stable as `tool` and
# `create_sdk_mcp_server`, but we guard the import so the app still runs
# (skills-only) if this SDK build differs.
_MCP_OK = True
try:
    from claude_agent_sdk import tool, create_sdk_mcp_server
except Exception:
    _MCP_OK = False


# Fake "enterprise systems" the tools read from - stand-ins for real services.
_CODING_STANDARDS = {
    "logging": "Use structured logging; never log secrets or PII. WARN level for "
               "recoverable issues, ERROR for failures needing attention.",
    "migrations": "All DB migrations must be reversible and reviewed by a DBA. "
                  "Destructive changes require a backfill + rollback plan.",
    "api": "Public API changes require versioning. No breaking changes to v1 "
           "without a deprecation window of 2 releases.",
    "secrets": "No hardcoded credentials. Use the platform secret store. "
               "PRs containing secrets are auto-blocked.",
}
_TICKETS = {
    "AB-1024": {"title": "Add /health endpoint", "approved": True, "approver": "j.lee"},
    "AB-2048": {"title": "Migrate orders table", "approved": False, "approver": None},
}


if _MCP_OK:
    @tool("lookup_coding_standard",
          "Look up the enterprise coding standard for a topic "
          "(logging, migrations, api, secrets).",
          {"topic": str})
    async def lookup_coding_standard(args):
        topic = (args.get("topic") or "").lower().strip()
        text = _CODING_STANDARDS.get(topic, f"No standard found for '{topic}'.")
        return {"content": [{"type": "text", "text": text}]}

    @tool("fetch_ticket",
          "Fetch a work item / ticket by id to verify it exists and is approved.",
          {"ticket_id": str})
    async def fetch_ticket(args):
        tid = (args.get("ticket_id") or "").upper().strip()
        t = _TICKETS.get(tid)
        if not t:
            text = f"Ticket {tid} not found."
        else:
            text = (f"{tid}: {t['title']} | approved={t['approved']} | "
                    f"approver={t['approver']}")
        return {"content": [{"type": "text", "text": text}]}

    @tool("get_sonar_rules",
          "Read the repository's local SonarQube quality profile and rules "
          "(severities + quality gate) so code can be checked against the "
          "team's configured ruleset.",
          {"repo_dir": str})
    async def get_sonar_rules(args):
        import json
        from pathlib import Path
        repo = args.get("repo_dir") or "."
        # look for a local sonar rules file in common locations
        candidates = [
            Path(repo) / "sonar" / "sonar-rules.json",
            Path(repo) / "sonar-rules.json",
            Path(repo) / ".sonar" / "rules.json",
        ]
        path = next((p for p in candidates if p.exists()), None)
        if not path:
            return {"content": [{"type": "text",
                    "text": f"No local Sonar rules file found under {repo}."}]}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Could not parse Sonar rules: {e}"}]}
        prof = data.get("qualityProfile", "unknown profile")
        lines = [f"Quality profile: {prof}", "Rules:"]
        for r in data.get("rules", []):
            lines.append(f"  [{r.get('severity')}] {r.get('key')} — "
                         f"{r.get('name')}: {r.get('description')}")
        gate = data.get("qualityGate", {}).get("conditions", [])
        if gate:
            lines.append("Quality gate:")
            for c in gate:
                lines.append(f"  {c.get('metric')} {c.get('op')} {c.get('threshold')} "
                             f"=> {c.get('onFail')}")
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    def build_mcp_server():
        return create_sdk_mcp_server(
            name="enterprise",
            version="1.0.0",
            tools=[lookup_coding_standard, fetch_ticket, get_sonar_rules],
        )


def capability_prompt(diff_text):
    return f"""
You are a release engineer assessing whether a pull request is ready to ship.
You have two special capabilities available - USE BOTH and make your usage
visible by calling them explicitly:

1. MCP TOOLS (server "enterprise"):
   - lookup_coding_standard(topic): get the house standard for logging /
     migrations / api / secrets. Call it for any topic the diff touches.
   - fetch_ticket(ticket_id): verify the work item referenced by the PR exists
     and is approved. If the PR mentions a ticket id (e.g. AB-1024), look it up.

2. SKILL "release-readiness-checklist":
   Invoke this Skill to load the official house rubric, then apply it.

Steps:
  a. Identify which standards topics the diff touches; call lookup_coding_standard
     for each.
  b. If a ticket id appears in the PR text, call fetch_ticket to verify approval.
  c. Invoke the release-readiness-checklist Skill and apply its rubric to the diff.
  d. Produce the scorecard the Skill specifies, with an overall
     GO / GO WITH CONDITIONS / NO-GO verdict, citing what the tools returned.

==================== PR DIFF ====================
{diff_text}
==================== END DIFF ====================
""".strip()


async def run_capability(diff_text, skills_dir) -> "AsyncIterator[dict]":
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    # Skills are only loaded when setting_sources is set AND cwd contains
    # .claude/skills/. We point cwd at the folder holding .claude/skills/.
    opts_kwargs = dict(
        model="claude-sonnet-4-6",
        cwd=skills_dir,
        setting_sources=["project"],      # <-- REQUIRED or skills won't load
        skills="all",                     # enable every discovered skill
        allowed_tools=["Skill", "Read", "Grep", "Glob"],
        max_turns=40,
    )

    mcp_servers = {}
    mcp_note = ""
    if _MCP_OK:
        mcp_servers["enterprise"] = build_mcp_server()
        # custom MCP tools are exposed as mcp__{server}__{tool}
        opts_kwargs["allowed_tools"] += [
            "mcp__enterprise__lookup_coding_standard",
            "mcp__enterprise__fetch_ticket",
            "mcp__enterprise__get_sonar_rules",
        ]
    else:
        mcp_note = ("In-process MCP API not found in this SDK build; running "
                    "skills-only. Update claude-agent-sdk to demo MCP tools.")

    if mcp_servers:
        opts_kwargs["mcp_servers"] = mcp_servers

    if mcp_note:
        yield {"kind": "text", "who": "System", "text": mcp_note}

    options = ClaudeAgentOptions(**opts_kwargs)

    final_text = []
    try:
        async for message in query(prompt=capability_prompt(diff_text), options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        final_text.append(block.text)
                        yield {"kind": "text", "who": "Release Agent", "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        yield {"kind": "tool", "who": "Release Agent",
                               "tool": block.name,
                               "summary": _summarize(block)}
            elif isinstance(message, SystemMessage):
                sub = getattr(message, "subtype", "") or ""
                if "task" in sub.lower():
                    data = getattr(message, "data", {}) or {}
                    yield {"kind": "task", "subtype": sub, "description": data.get("description", "")}
            elif isinstance(message, ResultMessage):
                yield {"kind": "result",
                       "cost": getattr(message, "total_cost_usd", None),
                       "turns": getattr(message, "num_turns", None),
                       "report_markdown": "\n\n".join(final_text)}
    except Exception as exc:
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}


def _summarize(block):
    name = block.name
    inp = block.input or {}
    if name.startswith("mcp__context7__") or "context7" in name.lower():
        short = name.split("__")[-1]
        arg = inp.get("libraryName") or inp.get("libraryId") or inp.get("query") or ""
        return f"Context7 (live docs): {short}({str(arg)[:50]})"
    if name.startswith("mcp__"):
        # mcp__enterprise__fetch_ticket -> "MCP: fetch_ticket(...)"
        short = name.split("__")[-1]
        if short == "get_sonar_rules":
            return f"MCP tool: get_sonar_rules({inp.get('repo_dir') or '.'})"
        arg = inp.get("topic") or inp.get("ticket_id") or ""
        return f"MCP tool: {short}({arg})"
    if name == "Skill":
        return f"Skill: {inp.get('command') or inp.get('name') or 'release-readiness-checklist'}"
    if name in ("Read", "Grep", "Glob"):
        return f"{name} {inp.get('path') or inp.get('pattern') or ''}".strip()
    return name


# =============================================================================
# Context7 docs-check : a focused demo of an EXTERNAL MCP server.
# The agent reads a code snippet/diff, figures out which library it uses, and
# calls Context7 to fetch CURRENT docs - then flags deprecated or wrong-version
# API usage. This is the "Build Faster" story: the agent writes against the
# real, up-to-date API instead of stale training data.
#
# Context7 is a hosted MCP server (no API key required for basic use).
# Server URL comes from your connected connectors: https://mcp.context7.com/mcp
# =============================================================================

CONTEXT7_URL = "https://mcp.context7.com/mcp"


def docs_check_prompt(code_text):
    return f"""
You are a developer-experience agent that checks code against CURRENT library
documentation, so the team writes against the real, up-to-date API instead of
outdated examples.

You have an MCP server "context7" with two tools:
  - resolve-library-id(libraryName, query): find the Context7 library id for a
    library (e.g. "FastAPI" -> "/tiangolo/fastapi").
  - query-docs(libraryId, query): fetch current docs/examples for that library.

Steps - make your tool usage visible by calling the tools explicitly:
  1. Read the code below and identify the main external library/framework it
     uses and what it's trying to do.
  2. Call resolve-library-id to get that library's Context7 id.
  3. Call query-docs with a specific question about the API the code uses
     (e.g. the current recommended way to do what this code does).
  4. Compare the code to what current docs say. Report:
     - Library + version assumptions detected in the code.
     - Anything deprecated, renamed, or not the current recommended approach.
     - The up-to-date snippet from the docs, and a concrete suggested fix.
  If the code already matches current best practice, say so plainly.

==================== CODE UNDER REVIEW ====================
{code_text}
==================== END CODE ====================
""".strip()


async def run_docs_check(code_text) -> "AsyncIterator[dict]":
    """Standalone Context7 (external MCP) demo. Yields the same UI event dicts."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    # External MCP server registered by URL. The SDK manages the connection;
    # Context7's tools are exposed as mcp__context7__<tool>.
    #
    # Alternative (stdio) if the hosted URL is unreachable or you prefer local:
    #   mcp_servers={"context7": {"type": "stdio", "command": "npx",
    #                             "args": ["-y", "@upstash/context7-mcp"]}}
    #   (requires Node.js / npx on the machine)
    options = ClaudeAgentOptions(
        model="claude-sonnet-4-6",
        mcp_servers={
            "context7": {"type": "http", "url": CONTEXT7_URL},
        },
        allowed_tools=[
            "mcp__context7__resolve-library-id",
            "mcp__context7__query-docs",
        ],
        max_turns=30,
    )

    final_text = []
    try:
        async for message in query(prompt=docs_check_prompt(code_text), options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        final_text.append(block.text)
                        yield {"kind": "text", "who": "DX Agent", "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        yield {"kind": "tool", "who": "DX Agent",
                               "tool": block.name, "summary": _summarize(block)}
            elif isinstance(message, SystemMessage):
                sub = getattr(message, "subtype", "") or ""
                if "task" in sub.lower():
                    data = getattr(message, "data", {}) or {}
                    yield {"kind": "task", "subtype": sub, "description": data.get("description", "")}
            elif isinstance(message, ResultMessage):
                yield {"kind": "result",
                       "cost": getattr(message, "total_cost_usd", None),
                       "turns": getattr(message, "num_turns", None),
                       "report_markdown": "\n\n".join(final_text)}
    except Exception as exc:
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}


# =============================================================================
# Local SonarQube rules check : in-process MCP tool reads the repo's own
# Sonar quality profile (sonar/sonar-rules.json) and the agent checks the diff
# against the team's CONFIGURED ruleset + quality gate. No SonarQube server or
# network needed - it reads the local rules file via the get_sonar_rules tool.
# =============================================================================

def sonar_prompt(code_text, repo_dir):
    return f"""
You are a code-quality gate that enforces the team's OWN SonarQube ruleset.

You have an MCP server "enterprise" with the tool:
  - get_sonar_rules(repo_dir): reads the repo's local Sonar quality profile -
    the configured rules, their severities, and the quality gate conditions.

Steps - make tool usage visible by calling the tool explicitly:
  1. Call get_sonar_rules with repo_dir = "{repo_dir}" to load the ruleset.
  2. Review the code/diff below against EACH rule. For every violation, report:
     rule key, severity, the offending line, and the fix.
  3. Apply the quality gate: if any new BLOCKER or CRITICAL violation exists,
     the gate result is FAIL; otherwise PASS (note any MAJOR/MINOR as warnings).
  4. End with: "QUALITY GATE: PASS" or "QUALITY GATE: FAIL" and a one-line reason.

Judge only against the loaded rules - do not invent rules that aren't in the profile.

==================== CODE UNDER REVIEW ====================
{code_text}
==================== END CODE ====================
""".strip()


async def run_sonar_check(code_text, repo_dir) -> "AsyncIterator[dict]":
    """In-process MCP demo: agent reads local Sonar rules and checks the code."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return
    if not _MCP_OK:
        yield {"kind": "error", "text": "In-process MCP API not available in this SDK build."}
        return

    options = ClaudeAgentOptions(
        model="claude-sonnet-4-6",
        cwd=repo_dir,
        mcp_servers={"enterprise": build_mcp_server()},
        allowed_tools=["mcp__enterprise__get_sonar_rules", "Read", "Glob", "Grep"],
        max_turns=25,
    )

    final_text = []
    try:
        async for message in query(prompt=sonar_prompt(code_text, repo_dir), options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        final_text.append(block.text)
                        yield {"kind": "text", "who": "Sonar Agent", "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        yield {"kind": "tool", "who": "Sonar Agent",
                               "tool": block.name, "summary": _summarize(block)}
            elif isinstance(message, SystemMessage):
                sub = getattr(message, "subtype", "") or ""
                if "task" in sub.lower():
                    data = getattr(message, "data", {}) or {}
                    yield {"kind": "task", "subtype": sub, "description": data.get("description", "")}
            elif isinstance(message, ResultMessage):
                yield {"kind": "result",
                       "cost": getattr(message, "total_cost_usd", None),
                       "turns": getattr(message, "num_turns", None),
                       "report_markdown": "\n\n".join(final_text)}
    except Exception as exc:
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}