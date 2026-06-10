
"""
review_team.py
--------------
Agent team that reviews an Azure DevOps pull request.

A REVIEW LEAD agent receives the PR diff (as text in the prompt), triages it,
and delegates to specialist subagents:
  - correctness-reviewer : logic bugs, edge cases, error handling, API misuse
  - security-reviewer    : injection, secrets, authz, unsafe deserialization, etc.
  - test-reviewer        : test coverage of the change, missing cases

The lead then consolidates findings into a single structured review
(Summary / Blocking / Should-fix / Nits / Verdict).

The diff is passed as DATA in the prompt; agents need no filesystem or bash.

Exposes run_review() as an async generator yielding UI event dicts.
"""

from __future__ import annotations

import os
from typing import AsyncIterator

from claude_agent_sdk import (
    query, ClaudeAgentOptions, AgentDefinition,
    AssistantMessage, SystemMessage, ResultMessage,
    TextBlock, ToolUseBlock,
)


def build_agents():
    return {
        "correctness-reviewer": AgentDefinition(
            description="Reviews a code diff for logic bugs, missed edge cases, "
                        "error handling, and incorrect API usage.",
            prompt=(
                "You are a senior engineer doing a correctness review of a pull "
                "request diff that is provided to you as text. Focus ONLY on "
                "correctness: logic errors, off-by-one, null/None handling, "
                "race conditions, unhandled errors, incorrect API usage, broken "
                "backward compatibility. For each finding give: file, a short "
                "title, severity (blocking/should-fix/nit), why it's a problem, "
                "and a concrete fix. Be specific and cite the code. If the diff "
                "looks correct, say so plainly. Do not comment on style/security/"
                "tests - other reviewers cover those."
            ),
            model="sonnet",
        ),
        "security-reviewer": AgentDefinition(
            description="Reviews a code diff for security issues: injection, "
                        "secrets, auth, unsafe input handling, crypto misuse.",
            prompt=(
                "You are an application security reviewer examining a pull "
                "request diff provided as text. Look for: injection (SQL/command/"
                "path), hardcoded secrets or credentials, missing authn/authz "
                "checks, unsafe deserialization, SSRF, weak crypto, unvalidated "
                "input, sensitive data in logs. For each finding give: file, "
                "title, severity (blocking/should-fix/nit), the risk, and a "
                "concrete remediation. If you find nothing, state that clearly "
                "rather than inventing issues."
            ),
            model="sonnet",
        ),
        "test-reviewer": AgentDefinition(
            description="Assesses whether the diff is adequately covered by tests "
                        "and identifies missing test cases.",
            prompt=(
                "You are a QA engineer reviewing a pull request diff provided as "
                "text. Assess test coverage of the CHANGE: are new code paths "
                "tested? Are edge cases and error paths covered? Are there tests "
                "in the diff at all? List specific missing test cases as concrete "
                "suggestions (Given/When/Then where useful). Severity each as "
                "blocking/should-fix/nit. Don't rewrite the implementation."
            ),
            model="sonnet",
        ),
    }


def review_lead_prompt(diff_text):
    return f"""
You are the REVIEW LEAD for a pull-request review. The full PR diff is given
below as text (no repo access - work from the diff).

Your job:
STEP 1 - TRIAGE
  Read the diff. Briefly note what the PR is trying to do and which areas
  warrant scrutiny (correctness, security, tests).

STEP 2 - DELEGATE (use the Agent tool)
  Invoke each specialist, passing them the relevant parts of the diff:
   - `correctness-reviewer`
   - `security-reviewer`
   - `test-reviewer`
  You may invoke them in whatever order makes sense.

STEP 3 - CONSOLIDATE
  Merge their findings into ONE review, de-duplicated and prioritized, in this
  exact markdown structure:

  ## Review Summary
  (2-3 sentences: what the PR does + overall assessment)

  ## Blocking
  (must fix before merge - or "None")

  ## Should-fix
  (important but not blocking - or "None")

  ## Nits
  (minor/optional - or "None")

  ## Test Coverage
  (assessment + specific missing tests)

  ## Verdict
  (Approve / Approve with comments / Request changes - one line, with reason)

Be concrete and cite files. Do not invent issues to seem thorough.

==================== PR DIFF ====================
{diff_text}
==================== END DIFF ====================
""".strip()


_LABELS = {
    "correctness-reviewer": "Correctness",
    "security-reviewer": "Security",
    "test-reviewer": "Tests",
}


async def run_review(diff_text) -> "AsyncIterator[dict]":
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    options = ClaudeAgentOptions(
        allowed_tools=["Agent"],          # diff is in the prompt; no fs/bash needed
        agents=build_agents(),
        model="claude-sonnet-4-6",
        max_turns=40,
    )

    final_text = []
    try:
        async for message in query(prompt=review_lead_prompt(diff_text), options=options):
            who = "Review Lead" if not getattr(message, "parent_tool_use_id", None) else "Specialist"
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        if who == "Review Lead":
                            final_text.append(block.text)
                        yield {"kind": "text", "who": who, "text": block.text}
                    elif isinstance(block, ToolUseBlock) and block.name == "Agent":
                        sub = (block.input or {}).get("subagent_type") or "specialist"
                        yield {"kind": "tool", "who": who,
                               "summary": f"Dispatching -> {_LABELS.get(sub, sub)}"}
            elif isinstance(message, SystemMessage):
                sub = getattr(message, "subtype", "") or ""
                if "task" in sub.lower():
                    data = getattr(message, "data", {}) or {}
                    yield {"kind": "task", "subtype": sub, "description": data.get("description", "")}
            elif isinstance(message, ResultMessage):
                yield {"kind": "result",
                       "cost": getattr(message, "total_cost_usd", None),
                       "turns": getattr(message, "num_turns", None),
                       "review_markdown": "\n\n".join(final_text)}
    except Exception as exc:
        yield {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}
