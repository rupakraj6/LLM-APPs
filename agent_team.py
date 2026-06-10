"""
agent_team.py
-------------
Agent-team backend for the password-reset / user-story workflow.

A TEAM LEAD agent:
  1. drafts a plan (PLAN.md)
  2. verifies the plan against the acceptance criteria (a gate)
  3. only then delegates to two subagents:
        - code-builder  -> feature.py
        - test-writer   -> test_feature.py
  4. reports a summary

Exposes `run_team(...)` as an async generator that yields UI-friendly
event dicts so a Streamlit (or any) front end can render live progress.

Requires:  pip install claude-agent-sdk   (Python 3.10+)
Auth:      export ANTHROPIC_API_KEY=sk-ant-...
"""

from __future__ import annotations

import os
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
    ToolResultBlock,
)


# --- Subagent definitions -----------------------------------------------------
def build_agents() -> dict[str, AgentDefinition]:
    return {
        "code-builder": AgentDefinition(
            description=(
                "Implements production code from a user story and an approved "
                "plan. Use this agent to WRITE the feature implementation."
            ),
            prompt=(
                "You are a senior Python engineer. Given a user story, its "
                "acceptance criteria, and an APPROVED PLAN, implement clean, "
                "well-structured, typed code that satisfies every criterion. "
                "Follow the approved plan. Write the implementation to a file "
                "named `feature.py`. Keep dependencies minimal. Add concise "
                "docstrings. Do NOT write tests — another agent handles that."
            ),
            tools=["Read", "Write", "Edit", "Glob", "Grep"],
            model="sonnet",
        ),
        "test-writer": AgentDefinition(
            description=(
                "Writes pytest test cases from a user story, the approved plan, "
                "and the implementation. Use this agent to AUTHOR the tests."
            ),
            prompt=(
                "You are a QA automation engineer. Given a user story, the "
                "APPROVED PLAN, and the implementation in `feature.py`, write "
                "thorough pytest test cases to a file named `test_feature.py`. "
                "Cover every acceptance criterion plus edge cases: invalid "
                "input, expired tokens, boundary conditions. Read `feature.py` "
                "first to match the actual API. Use clear test names and "
                "arrange/act/assert structure. Do NOT modify the implementation."
            ),
            tools=["Read", "Write", "Edit", "Glob", "Grep"],
            model="sonnet",
        ),
    }


def team_lead_prompt(user_story: str) -> str:
    return f"""
You are the TEAM LEAD for a small engineering team. You own delivery of this
user story and you coordinate two specialists via the Agent tool:
- `code-builder`: writes the implementation
- `test-writer`: writes the pytest tests

User story:
{user_story}

Work in this exact order. Do NOT skip the verification gate.

STEP 1 - DRAFT PLAN
  Write a concrete delivery plan: the module/function design the code-builder
  should follow, the public API surface, and the list of test scenarios the
  test-writer must cover (including edge cases). Write this plan to `PLAN.md`.

STEP 2 - VERIFY THE PLAN (gate)
  Critically review your own PLAN.md against the acceptance criteria. Check:
   - Every acceptance criterion maps to at least one design element AND one test.
   - All stated constraints and edge cases are covered.
   - No criterion is unaddressed and nothing is out of scope.
  If the plan has gaps, REVISE PLAN.md and re-verify. Only proceed once the
  plan fully satisfies the criteria. State explicitly: "PLAN VERIFIED" before
  Step 3.

STEP 3 - DELEGATE (only after the plan is verified)
  a. Invoke `code-builder`, passing the relevant parts of the approved plan,
     to implement feature.py.
  b. Then invoke `test-writer`, passing the approved test scenarios, to write
     test_feature.py.

STEP 4 - REPORT
  Summarize the verified plan, what each agent produced, and confirm every
  acceptance criterion is covered by both code and tests.
""".strip()


# Map raw subagent keys to friendly labels for the UI.
_AGENT_LABELS = {
    "code-builder": "Code Builder",
    "test-writer": "Test Writer",
}


async def run_team(user_story: str, workdir: str) -> AsyncIterator[dict]:
    """
    Run the agent team and yield UI-friendly event dicts.

    Each yielded dict has a "kind" field:
      - {"kind": "text",   "who": <agent>, "text": ...}
      - {"kind": "tool",   "who": <agent>, "tool": ..., "summary": ...}
      - {"kind": "task",   "subtype": ..., "description": ...}   # subagent lifecycle
      - {"kind": "result", "cost": ..., "turns": ..., "is_error": ...}
      - {"kind": "error",  "text": ...}
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)

    options = ClaudeAgentOptions(
        allowed_tools=["Read", "Write", "Edit", "Glob", "Grep", "Agent"],
        agents=build_agents(),
        model="claude-sonnet-4-6",   # team-lead model
        cwd=str(work),               # agents read/write files here
        max_turns=40,
    )

    def label_for(msg) -> str:
        # parent_tool_use_id is set on messages emitted from inside a subagent.
        pid = getattr(msg, "parent_tool_use_id", None)
        return "Team Lead" if not pid else "Subagent"

    try:
        async for message in query(prompt=team_lead_prompt(user_story), options=options):
            who = label_for(message)

            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        if block.text.strip():
                            yield {"kind": "text", "who": who, "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        summary = _summarize_tool(block)
                        yield {
                            "kind": "tool",
                            "who": who,
                            "tool": block.name,
                            "summary": summary,
                        }

            elif isinstance(message, SystemMessage):
                # Subagent lifecycle shows up as system messages
                # (task_started / task_progress / task_completed, etc.).
                sub = getattr(message, "subtype", "") or ""
                data = getattr(message, "data", {}) or {}
                desc = data.get("description") or ""
                if "task" in sub.lower():
                    yield {"kind": "task", "subtype": sub, "description": desc}

            elif isinstance(message, ResultMessage):
                yield {
                    "kind": "result",
                    "cost": getattr(message, "total_cost_usd", None),
                    "turns": getattr(message, "num_turns", None),
                    "is_error": getattr(message, "is_error", False),
                }

    except Exception as exc:  # surface SDK / CLI errors in the UI
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}


def _summarize_tool(block: ToolUseBlock) -> str:
    """Short human-readable line describing a tool call."""
    name = block.name
    inp = block.input or {}
    if name == "Agent":
        sub = inp.get("subagent_type") or inp.get("agent") or "subagent"
        sub = _AGENT_LABELS.get(sub, sub)
        return f"Dispatching → {sub}"
    if name in ("Write", "Edit"):
        return f"{name} {inp.get('file_path', '')}".strip()
    if name == "Read":
        return f"Read {inp.get('file_path', '')}".strip()
    if name in ("Grep", "Glob"):
        return f"{name} {inp.get('pattern', '')}".strip()
    return name


# Files we surface in the UI after a run.
OUTPUT_FILES = ["PLAN.md", "feature.py", "test_feature.py"]


def read_outputs(workdir: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for fname in OUTPUT_FILES:
        p = Path(workdir) / fname
        if p.exists():
            out[fname] = p.read_text(encoding="utf-8", errors="replace")
    return out
