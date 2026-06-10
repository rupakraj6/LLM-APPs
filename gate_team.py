"""
gate_team.py
------------
Pre-release gate agent team. Given an ADO PR diff (as text), a RELEASE LEAD
agent runs a go/no-go gate by delegating to gate-check specialists:

  - compat-gate      : breaking changes / backward compatibility
  - coverage-gate    : test & coverage adequacy for a release
  - rollback-gate    : migration & rollback safety (DB, config, feature flags)
  - ops-gate         : observability & ops readiness (logging, metrics, docs)

Each specialist returns a verdict (PASS / WARN / FAIL) with reasons. The lead
aggregates them into a single release-readiness scorecard + overall GO / NO-GO.

The diff is passed as DATA in the prompt; agents need no filesystem or bash.

Exposes run_gate() as an async generator yielding UI event dicts.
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
        "compat-gate": AgentDefinition(
            description="Release gate: detects breaking changes and backward-"
                        "compatibility risks in a PR diff.",
            prompt=(
                "You are a release engineer checking a PR diff (given as text) "
                "for BREAKING CHANGES and backward-compatibility risk before "
                "release. Look for: changed/removed public API signatures, "
                "altered request/response schemas, renamed or dropped DB columns, "
                "changed config keys, modified default behavior, and contract "
                "changes that could break existing consumers. Return a verdict "
                "line exactly as 'VERDICT: PASS', 'VERDICT: WARN', or "
                "'VERDICT: FAIL', then bullet reasons citing files. WARN = risky "
                "but shippable with care; FAIL = will break consumers."
            ),
            model="sonnet",
        ),
        "coverage-gate": AgentDefinition(
            description="Release gate: judges whether tests/coverage are adequate "
                        "to release this change.",
            prompt=(
                "You are a release QA gatekeeper reviewing a PR diff (text). "
                "Decide if test coverage is ADEQUATE TO RELEASE: are the new/"
                "changed code paths tested, are critical and error paths covered, "
                "are there any tests at all for risky changes? "
                "IMPORTANT: if a TEST EXECUTION STATUS section is provided, treat "
                "it as AUTHORITATIVE and decide from it first: status 'failed' or "
                "'not_executed' => VERDICT: FAIL (a change whose tests failed or "
                "never ran must not ship); status 'in_progress' => VERDICT: WARN "
                "(tests not finished, cannot pass yet); status 'build_only' => "
                "VERDICT: WARN (a build succeeded but published no test results, so "
                "test execution cannot be confirmed - call this out); status "
                "'passed' => start from PASS and only lower it if the diff shows "
                "clearly untested new logic. Return a verdict line exactly "
                "'VERDICT: PASS', 'VERDICT: WARN', or 'VERDICT: FAIL', then bullet "
                "reasons citing the test status and the diff. FAIL = critical logic "
                "ships untested or with failing/never-run tests."
            ),
            model="sonnet",
        ),
        "rollback-gate": AgentDefinition(
            description="Release gate: assesses migration and rollback safety "
                        "(DB migrations, config, feature flags).",
            prompt=(
                "You are a release safety engineer reviewing a PR diff (text) for "
                "ROLLBACK & MIGRATION SAFETY. Look for: irreversible DB migrations, "
                "destructive schema changes, data backfills, config changes that "
                "can't be rolled back cleanly, missing feature flags for risky "
                "behavior, and ordering hazards between deploy and migration. "
                "Return 'VERDICT: PASS', 'VERDICT: WARN', or 'VERDICT: FAIL' then "
                "bullet reasons. FAIL = cannot safely roll back if the release goes wrong."
            ),
            model="sonnet",
        ),
        "ops-gate": AgentDefinition(
            description="Release gate: checks observability and operational "
                        "readiness (logging, metrics, alerts, docs).",
            prompt=(
                "You are an SRE reviewing a PR diff (text) for OPERATIONAL "
                "READINESS. Check: is new behavior observable (logs, metrics, "
                "traces)? Are errors surfaced? Are there docs/runbook updates for "
                "anything operationally significant? Any noisy-logging or "
                "secret-in-logs risks? Return 'VERDICT: PASS', 'VERDICT: WARN', "
                "or 'VERDICT: FAIL' then bullet reasons. Most PRs are PASS/WARN "
                "here; reserve FAIL for changes that are operationally blind."
            ),
            model="sonnet",
        ),
    }


def gate_lead_prompt(diff_text, test_status_text=""):
    ts_block = ""
    if test_status_text:
        ts_block = (
            "\n==================== TEST EXECUTION STATUS (from Azure DevOps) "
            "====================\n" + test_status_text +
            "\nThis is authoritative CI data. The coverage gate must use it: "
            "failed or not_executed => FAIL; in_progress => WARN.\n"
            "================================================================\n"
        )
    return f"""
You are the RELEASE LEAD running a pre-release go/no-go gate on a pull request.
The full PR diff is provided below as text (no repo access - work from the diff).
{ts_block}
STEP 1 - TRIAGE
  Briefly note what the PR does and what release risks stand out.

STEP 2 - RUN THE GATES (use the Agent tool)
  Invoke each gate specialist with the relevant parts of the diff:
   - `compat-gate`     (breaking changes / backward compatibility)
   - `coverage-gate`   (test & coverage adequacy) - ALSO pass it the TEST
     EXECUTION STATUS above verbatim, as it is authoritative for this gate
   - `rollback-gate`   (migration & rollback safety)
   - `ops-gate`        (observability & ops readiness)

STEP 3 - AGGREGATE INTO A RELEASE DECISION
  Produce a scorecard in EXACTLY this markdown structure:

  ## Release Readiness: <GO | GO WITH CONDITIONS | NO-GO>

  | Gate | Verdict | Notes |
  |------|---------|-------|
  | Backward compatibility | PASS/WARN/FAIL | one line |
  | Test coverage | PASS/WARN/FAIL | one line |
  | Rollback & migration | PASS/WARN/FAIL | one line |
  | Observability & ops | PASS/WARN/FAIL | one line |

  ## Decision rationale
  (2-4 sentences. Rule: any FAIL => NO-GO. Any WARN (no FAIL) => GO WITH
  CONDITIONS, list the conditions. All PASS => GO.)

  ## Required before release
  (concrete checklist items, or "None")

  ## Release summary
  A concise, human-readable note a release manager can paste into a change
  record or ticket. Include, as short bullets:
   - What's changing (1-2 lines, plain language - what this PR delivers)
   - Risk level: Low / Medium / High, with the single biggest risk named
   - Deployment notes (migrations, config, feature flags, ordering - or "none")
   - Rollback plan (how to undo if it goes wrong - or "no special steps")
   - Test status (from the CI data above: passed / failed / not run)
  Keep it factual and tied to what's actually in the diff and the gate findings.

Be decisive and cite files. Do not invent issues.

==================== PR DIFF ====================
{diff_text}
==================== END DIFF ====================
""".strip()


_LABELS = {
    "compat-gate": "Compatibility",
    "coverage-gate": "Coverage",
    "rollback-gate": "Rollback",
    "ops-gate": "Ops",
}


async def run_gate(diff_text, test_status_text="") -> "AsyncIterator[dict]":
    if not os.environ.get("ANTHROPIC_API_KEY"):
        yield {"kind": "error", "text": "ANTHROPIC_API_KEY is not set."}
        return

    options = ClaudeAgentOptions(
        allowed_tools=["Agent"],
        agents=build_agents(),
        model="claude-sonnet-4-6",
        max_turns=50,
    )

    final_text = []
    try:
        async for message in query(prompt=gate_lead_prompt(diff_text, test_status_text), options=options):
            who = "Release Lead" if not getattr(message, "parent_tool_use_id", None) else "Gate"
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        if who == "Release Lead":
                            final_text.append(block.text)
                        yield {"kind": "text", "who": who, "text": block.text}
                    elif isinstance(block, ToolUseBlock) and block.name == "Agent":
                        sub = (block.input or {}).get("subagent_type") or "gate"
                        yield {"kind": "tool", "who": who,
                               "summary": f"Running -> {_LABELS.get(sub, sub)}"}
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