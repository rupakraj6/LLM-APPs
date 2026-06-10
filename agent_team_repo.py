"""
agent_team_repo.py
------------------
Repo-aware agent team for the hackathon demo.

Given a user story AND a path to an existing git repository, a TEAM LEAD agent:
  1. EXPLORES the existing repo (structure, conventions, relevant files)
  2. drafts a plan grounded in that codebase (PLAN.md, inside the repo)
  3. verifies the plan against the acceptance criteria (a gate)
  4. delegates to two subagents that work IN PLACE on the repo:
        - code-builder  -> creates/updates the necessary source files
        - test-writer   -> adds/updates tests next to the code
  5. reports a summary + the git diff

Exposes `run_team(...)` as an async generator yielding UI event dicts.

Requires:  pip install claude-agent-sdk   (Python 3.10+)
Auth:      export ANTHROPIC_API_KEY=sk-ant-...
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import AsyncIterator

from claude_agent_sdk import (
    query,
    ClaudeAgentOptions,
    AgentDefinition,
    AssistantMessage,
    SystemMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)


# --- Subagent definitions -----------------------------------------------------
def build_agents() -> dict[str, AgentDefinition]:
    return {
        "code-builder": AgentDefinition(
            description=(
                "Implements or updates production code in an EXISTING repo from "
                "a user story and an approved plan. Use this agent to WRITE or "
                "MODIFY source files in place."
            ),
            prompt=(
                "You are a senior engineer working inside an EXISTING codebase. "
                "You are given a user story, its acceptance criteria, and an "
                "APPROVED PLAN that names the specific files to change. "
                "Before writing, READ the files you intend to modify and any "
                "neighbouring code so you MATCH the project's existing language, "
                "framework, style, naming, and import conventions. Make the "
                "smallest change that satisfies the story. Prefer EDITING "
                "existing files over creating new ones unless the plan says to "
                "add a file. Do NOT write tests — another agent handles that. "
                "Do NOT reformat unrelated code or change the public API beyond "
                "what the story requires."
            ),
            tools=["Read", "Write", "Edit", "Glob", "Grep", "Bash"],
            model="sonnet",
        ),
        "test-writer": AgentDefinition(
            description=(
                "Adds or updates tests in an EXISTING repo to cover the user "
                "story. Use this agent to AUTHOR tests that match the repo's "
                "existing test framework and layout."
            ),
            prompt=(
                "You are a QA automation engineer working inside an EXISTING "
                "codebase. Given the user story, the APPROVED PLAN, and the "
                "code changes just made, FIRST inspect how the repo already "
                "structures tests (framework, folder, naming) by reading "
                "existing test files. Then add or update tests that follow the "
                "SAME conventions and cover every acceptance criterion plus "
                "edge cases. Read the changed source files to match the actual "
                "API. Run the test suite with Bash to confirm your new tests "
                "are collected. Do NOT modify the implementation."
            ),
            tools=["Read", "Write", "Edit", "Glob", "Grep", "Bash"],
            model="sonnet",
        ),
    }


def team_lead_prompt(user_story: str, branch: str) -> str:
    return f"""
You are the TEAM LEAD working inside an EXISTING git repository (your current
working directory). You own delivery of this user story and coordinate two
specialists via the Agent tool:
- `code-builder`: creates/updates the implementation in place
- `test-writer`: adds/updates tests in place

User story:
{user_story}

Work in this exact order.

STEP 0 - PREP
  You are on a dedicated branch named `{branch}` (already created for you).
  All your changes stay on this branch.

STEP 1 - EXPLORE THE REPO
  Investigate the codebase before designing anything. Use Glob/Grep/Read to
  learn: the main language and framework, the directory layout, where similar
  features live, the test framework and how tests are organised, and the naming
  and style conventions. Identify the SPECIFIC existing files that this story
  will touch, and whether any new files are genuinely needed.

STEP 2 - DRAFT PLAN
  Write `PLAN.md` at the repo root. It must name the exact files to create or
  modify, the change to each, the public API/contract, and the list of test
  scenarios (including edge cases) — all grounded in what you found in STEP 1.

STEP 3 - VERIFY THE PLAN (gate)
  Review PLAN.md against the acceptance criteria. Confirm every criterion maps
  to a concrete file change AND a test, that the plan fits the repo's existing
  conventions, and that the change stays minimal and in scope. Revise if needed.
  State "PLAN VERIFIED" before STEP 4.

STEP 4 - DELEGATE (only after the plan is verified)
  a. Invoke `code-builder` with the relevant parts of the approved plan to make
     the code changes in place.
  b. Then invoke `test-writer` with the approved test scenarios to add/update
     tests in place.

STEP 5 - REPORT
  Summarise: which files changed, how each acceptance criterion is satisfied by
  code and covered by tests, and any follow-ups. Do NOT commit or push — the
  human will review the diff.
""".strip()


_AGENT_LABELS = {"code-builder": "Code Builder", "test-writer": "Test Writer"}


# --- git helpers (run by the host app, not the agent) -------------------------
def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True
    )


def prepare_branch(repo: str, branch: str) -> tuple[bool, str]:
    """Create/checkout a demo branch so the working tree stays reviewable."""
    if not (Path(repo) / ".git").exists():
        return False, f"{repo} is not a git repository (no .git found)."
    status = _git(repo, "status", "--porcelain")
    if status.stdout.strip():
        return False, (
            "Repo has uncommitted changes. Commit or stash them first so the "
            "demo diff is clean."
        )
    res = _git(repo, "checkout", "-B", branch)
    if res.returncode != 0:
        return False, res.stderr.strip()
    return True, f"On branch {branch}"


def git_diff_stat(repo: str) -> str:
    res = _git(repo, "diff", "--stat")
    return res.stdout.strip() or "(no changes yet)"


def git_diff(repo: str) -> str:
    res = _git(repo, "diff")
    return res.stdout


async def run_team(
    user_story: str,
    repo_path: str,
    branch: str = "feature/agent-demo",
    permission_mode: str = "acceptEdits",
) -> AsyncIterator[dict]:
    """Run the repo-aware team. Yields UI event dicts (see app for shapes)."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    repo = str(Path(repo_path).expanduser().resolve())
    if not Path(repo).is_dir():
        yield {"kind": "error", "text": f"Repo path does not exist: {repo}"}
        return

    ok, msg = prepare_branch(repo, branch)
    yield {"kind": "git", "text": msg}
    if not ok:
        yield {"kind": "error", "text": "Aborting: " + msg}
        return

    options = ClaudeAgentOptions(
        allowed_tools=["Read", "Write", "Edit", "Glob", "Grep", "Bash", "Agent"],
        agents=build_agents(),
        model="claude-sonnet-4-6",
        cwd=repo,                      # <-- the agent operates on the real repo
        permission_mode=permission_mode,   # acceptEdits = no per-edit prompts
        max_turns=60,
    )

    def label_for(message) -> str:
        return "Team Lead" if not getattr(message, "parent_tool_use_id", None) else "Subagent"

    try:
        async for message in query(
            prompt=team_lead_prompt(user_story, branch), options=options
        ):
            who = label_for(message)
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        yield {"kind": "text", "who": who, "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        yield {
                            "kind": "tool",
                            "who": who,
                            "tool": block.name,
                            "summary": _summarize_tool(block),
                        }
            elif isinstance(message, SystemMessage):
                sub = getattr(message, "subtype", "") or ""
                if "task" in sub.lower():
                    data = getattr(message, "data", {}) or {}
                    yield {"kind": "task", "subtype": sub,
                           "description": data.get("description", "")}
            elif isinstance(message, ResultMessage):
                yield {
                    "kind": "result",
                    "cost": getattr(message, "total_cost_usd", None),
                    "turns": getattr(message, "num_turns", None),
                    "is_error": getattr(message, "is_error", False),
                }
        # After the run, surface the diff for review.
        yield {"kind": "diff", "stat": git_diff_stat(repo), "diff": git_diff(repo)}
    except Exception as exc:
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}


def _summarize_tool(block: ToolUseBlock) -> str:
    name, inp = block.name, (block.input or {})
    if name == "Agent":
        sub = inp.get("subagent_type") or inp.get("agent") or "subagent"
        return f"Dispatching → {_AGENT_LABELS.get(sub, sub)}"
    if name in ("Write", "Edit"):
        return f"{name} {inp.get('file_path', '')}".strip()
    if name == "Read":
        return f"Read {inp.get('file_path', '')}".strip()
    if name == "Bash":
        return f"$ {inp.get('command', '')}"[:120]
    if name in ("Grep", "Glob"):
        return f"{name} {inp.get('pattern', '')}".strip()
    return name
