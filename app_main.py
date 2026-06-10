"""
app_main.py
-----------
CodeSwarm - unified multi-team console with three tabs:

  1. Build      : user story -> code + tests in an existing repo   (agent_team_repo)
  2. Review     : ADO PR URL -> multi-specialist code review        (review_team)
  3. Release    : ADO PR URL -> pre-release go/no-go gate           (gate_team)

Run:
    pip install streamlit claude-agent-sdk python-dotenv requests
    export ANTHROPIC_API_KEY=sk-ant-...
    streamlit run app_main.py
"""

from __future__ import annotations

import asyncio
import os

import streamlit as st

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from agent_team_repo import run_team
from ado_client import parse_pr_url, ADOClient, render_diff_for_prompt
from review_team import run_review
from gate_team import run_gate
from capability_team import run_capability, run_docs_check, run_sonar_check


st.set_page_config(page_title="CodeSwarm", layout="wide")

# ----------------------------- shared styling -----------------------------
st.markdown("""
<style>
.brand{display:flex;align-items:center;gap:13px;margin:2px 0 10px 0;}
.brand-word{font-family:'Arial Black',Arial,sans-serif;font-weight:900;
  font-size:30px;letter-spacing:1px;line-height:1;}
.brand-word .c1{color:#e8eef9;}
.brand-word .c2{color:#22d3ee;}
.brand-sub{font-family:Consolas,monospace;font-size:10px;letter-spacing:3px;
  color:#8a98b5;text-transform:uppercase;margin-top:3px;}
.team-head{font-size:11px;letter-spacing:2px;color:#8a98b5;
  text-transform:uppercase;margin:0 0 8px 2px;}
.team-row{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:6px;}
.agent-card{flex:1 1 0;min-width:140px;border-radius:10px;padding:8px 12px;
  border:1px solid #27324a;background:#121a2e;position:relative;}
.agent-card.lead{background:linear-gradient(135deg,#1a0f2e,#2a1030);border-color:#7a2e6a;}
.agent-card.active{border-color:#22d3ee;box-shadow:0 0 0 1px #22d3ee,0 0 14px rgba(34,211,238,.35);}
.agent-card.done{border-color:#a3e635;}
.agent-name{font-weight:700;font-size:13px;color:#e8eef9;margin:0;}
.agent-role{font-size:9px;letter-spacing:.5px;color:#8a98b5;text-transform:uppercase;margin:1px 0 3px 0;}
.agent-model{font-family:Consolas,monospace;font-size:10px;color:#7c8aa8;margin:0;}
.agent-emoji{font-size:14px;margin-right:5px;}
.status-pill{position:absolute;top:8px;right:8px;font-size:8px;letter-spacing:.5px;
  padding:2px 6px;border-radius:20px;font-weight:700;text-transform:uppercase;}
.pill-idle{background:#1e2740;color:#8a98b5;}
.pill-active{background:#22d3ee;color:#06121b;}
.pill-done{background:#a3e635;color:#10210a;}
</style>
""", unsafe_allow_html=True)

LOGO_SVG = """
<svg width="46" height="46" viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">
  <g stroke="#2b3a57" stroke-width="3">
    <line x1="50" y1="50" x2="50" y2="18"/><line x1="50" y1="50" x2="78" y2="34"/>
    <line x1="50" y1="50" x2="78" y2="66"/><line x1="50" y1="50" x2="50" y2="82"/>
    <line x1="50" y1="50" x2="22" y2="66"/><line x1="50" y1="50" x2="22" y2="34"/>
  </g>
  <circle cx="50" cy="18" r="7" fill="#22d3ee"/><circle cx="78" cy="34" r="7" fill="#22d3ee"/>
  <circle cx="78" cy="66" r="7" fill="#e879f9"/><circle cx="50" cy="82" r="7" fill="#e879f9"/>
  <circle cx="22" cy="66" r="7" fill="#a3e635"/><circle cx="22" cy="34" r="7" fill="#a3e635"/>
  <circle cx="50" cy="50" r="11" fill="#0a0e1a" stroke="#22d3ee" stroke-width="3"/>
  <circle cx="50" cy="50" r="4.5" fill="#22d3ee"/>
</svg>
"""

PILL = {"idle": ("IDLE", "pill-idle"), "active": ("ACTIVE", "pill-active"), "done": ("DONE", "pill-done")}


def render_brand():
    st.markdown(
        f'<div class="brand">{LOGO_SVG}<div>'
        f'<div class="brand-word"><span class="c1">CODE</span><span class="c2">SWARM</span></div>'
        f'<div class="brand-sub">Build Faster &middot; Deploy Confidently</div>'
        f'</div></div>', unsafe_allow_html=True)


def render_team(container, agents, status_map):
    cards = []
    for a in agents:
        s = status_map.get(a["key"], "idle")
        label, pill_cls = PILL[s]
        cls = "agent-card lead" if a["lead"] else "agent-card"
        cls += " active" if s == "active" else (" done" if s == "done" else "")
        cards.append(
            f'<div class="{cls}"><span class="status-pill {pill_cls}">{label}</span>'
            f'<p class="agent-name"><span class="agent-emoji">{a["emoji"]}</span>{a["name"]}</p>'
            f'<p class="agent-role">{a["role"]}</p>'
            f'<p class="agent-model">{a["model"]}</p></div>'
        )
    container.markdown('<div class="team-head">&#129302; Your Team</div>'
                       '<div class="team-row">' + "".join(cards) + '</div>',
                       unsafe_allow_html=True)


def advance_cards(status_map, agents, summary):
    """Flip the specialist whose key appears in the dispatch summary to active."""
    for a in agents:
        if not a["lead"] and a["key"] in summary:
            for k, v in list(status_map.items()):
                if k != "lead" and v == "active":
                    status_map[k] = "done"
            status_map[a["key"]] = "active"


# ----------------------------- agent rosters -----------------------------
SONNET, OPUS = "claude-sonnet-4-6", "claude-opus-4-7"
CROWN, LAPTOP, FLASK, SHIELD = "\U0001F451", "\U0001F4BB", "\U0001F9EA", "\U0001F6E1"
MAG, ROCKET = "\U0001F50D", "\U0001F680"

BUILD_AGENTS = [
    {"key": "lead", "emoji": CROWN, "name": "Aria", "role": "Team Lead", "model": OPUS, "lead": True},
    {"key": "Code Builder", "emoji": LAPTOP, "name": "Dev", "role": "Senior Developer", "model": SONNET, "lead": False},
    {"key": "Test Writer", "emoji": FLASK, "name": "Quinn", "role": "Senior QA Engineer", "model": SONNET, "lead": False},
]
REVIEW_AGENTS = [
    {"key": "lead", "emoji": CROWN, "name": "Aria", "role": "Review Lead", "model": OPUS, "lead": True},
    {"key": "Correctness", "emoji": LAPTOP, "name": "Dev", "role": "Correctness Reviewer", "model": SONNET, "lead": False},
    {"key": "Security", "emoji": SHIELD, "name": "Sec", "role": "Security Reviewer", "model": SONNET, "lead": False},
    {"key": "Tests", "emoji": FLASK, "name": "Quinn", "role": "Test Reviewer", "model": SONNET, "lead": False},
]
GATE_AGENTS = [
    {"key": "lead", "emoji": CROWN, "name": "Aria", "role": "Release Lead", "model": OPUS, "lead": True},
    {"key": "Compatibility", "emoji": MAG, "name": "Cora", "role": "Compatibility Gate", "model": SONNET, "lead": False},
    {"key": "Coverage", "emoji": FLASK, "name": "Quinn", "role": "Coverage Gate", "model": SONNET, "lead": False},
    {"key": "Rollback", "emoji": ROCKET, "name": "Rollo", "role": "Rollback Gate", "model": SONNET, "lead": False},
    {"key": "Ops", "emoji": SHIELD, "name": "Otto", "role": "Ops Gate", "model": SONNET, "lead": False},
]


# ----------------------------- sidebar config -----------------------------
with st.sidebar:
    render_brand()
    st.header("Configuration")
    key = st.text_input("ANTHROPIC_API_KEY",
                        value=os.environ.get("ANTHROPIC_API_KEY", ""), type="password")
    if key:
        os.environ["ANTHROPIC_API_KEY"] = key
    pat = st.text_input("Azure DevOps PAT (Code: Read)",
                        value=os.environ.get("ADO_PAT", ""), type="password",
                        help="Needed for the Review and Release tabs.")


# ----------------------------- generic PR-diff driver -----------------------------
def fetch_diff(pr_url):
    ref = parse_pr_url(pr_url)
    st.info(f"Org: {ref.org} | Project: {ref.project} | Repo: {ref.repo} | PR #{ref.pr_id}")
    client = ADOClient(pat)
    bundle = client.fetch(ref)
    return ref, bundle, render_diff_for_prompt(bundle)


def split_release_summary(md):
    """Separate the '## Release summary' section from the rest of the report.
    Returns (scorecard_md, summary_md). summary_md is '' if no section found."""
    if not md:
        return md, ""
    marker = "## Release summary"
    idx = md.find(marker)
    if idx == -1:
        # tolerate minor heading variations
        for alt in ("## Release Summary", "##Release summary", "### Release summary"):
            idx = md.find(alt)
            if idx != -1:
                marker = alt
                break
    if idx == -1:
        return md, ""
    scorecard = md[:idx].rstrip()
    summary = md[idx + len(marker):].strip()
    return scorecard, summary


async def drive_diff_team(runner, diff_text, agents, log_box, status, team_box, status_map, result_key):
    lines, result_md = [], ""
    status_map["lead"] = "active"
    render_team(team_box, agents, status_map)

    def render():
        log_box.markdown("\n\n".join(lines[-200:]))

    async for ev in runner(diff_text):
        kind = ev.get("kind")
        if kind == "text":
            lines.append(f"**{ev['who']}**\n\n{ev['text']}")
        elif kind == "tool":
            summary = ev["summary"]
            lines.append(f"`{ev['who']} - {summary}`")
            status.update(label=summary)
            advance_cards(status_map, agents, summary)
            render_team(team_box, agents, status_map)
        elif kind == "task":
            lines.append(f"`{ev['subtype']}` {ev['description']}")
        elif kind == "result":
            cost = ev.get("cost")
            cost_str = f"${cost:.4f}" if isinstance(cost, (int, float)) else "n/a"
            lines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cost_str}")
            result_md = ev.get(result_key, "")
            for a in agents:
                status_map[a["key"]] = "done"
            render_team(team_box, agents, status_map)
            status.update(label="Complete", state="complete")
        elif kind == "error":
            lines.append(f"**Error:** {ev['text']}")
            status.update(label="Error", state="error")
        render()
    return result_md


# =============================== UI ===============================
render_brand()
tab_build, tab_review, tab_release, tab_caps = st.tabs(
    ["1 - Build (story to code+tests)",
     "2 - Review (PR review)",
     "3 - Release (pre-release gate)",
     "4 - Capabilities (MCP + Skills)"]
)

# ---------- TAB 1: BUILD ----------
with tab_build:
    st.caption("Aria explores the repo, plans & verifies, then delegates edits to Dev and Quinn.")
    tb_box = st.empty()
    tb_status = {a["key"]: "idle" for a in BUILD_AGENTS}
    render_team(tb_box, BUILD_AGENTS, tb_status)

    repo_path = st.text_input("Local repo path", value="",
                            placeholder="/home/you/projects/my-service", key="repo_path")
    col1, col2 = st.columns(2)
    branch = col1.text_input("Demo branch", value="feature/agent-demo", key="branch")
    mode = col2.selectbox("Permission mode", ["acceptEdits", "default", "plan"], key="mode")
    story = st.text_area("User story", height=160, key="story",
        value=("As an API user, I want a /health endpoint that returns service "
               "status and version.\n\nAcceptance criteria:\n"
               "- GET /health returns 200 with JSON {\"status\":\"ok\",\"version\":<v>}.\n"
               "- Version read from existing config/package metadata.\n"
               "- A test verifies the status code and JSON shape."))
    if st.button("Run Build team", type="primary", key="run_build"):
        if not repo_path.strip():
            st.warning("Enter a local repo path.")
        elif not os.environ.get("ANTHROPIC_API_KEY"):
            st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        else:
            async def _b(log_box, status):
                lines, diff_payload = [], {}
                tb_status["lead"] = "active"; render_team(tb_box, BUILD_AGENTS, tb_status)
                def render(): log_box.markdown("\n\n".join(lines[-200:]))
                async for ev in run_team(story, repo_path, branch=branch, permission_mode=mode):
                    k = ev.get("kind")
                    if k == "git": lines.append(f"`{ev['text']}`")
                    elif k == "text": lines.append(f"**{ev['who']}**\n\n{ev['text']}")
                    elif k == "tool":
                        lines.append(f"`{ev['who']} - {ev['summary']}`")
                        if ev.get("tool") == "Agent":
                            status.update(label=ev["summary"])
                            advance_cards(tb_status, BUILD_AGENTS, ev["summary"])
                            render_team(tb_box, BUILD_AGENTS, tb_status)
                    elif k == "task": lines.append(f"`{ev['subtype']}` {ev['description']}")
                    elif k == "result":
                        c = ev.get("cost"); cs = f"${c:.4f}" if isinstance(c,(int,float)) else "n/a"
                        lines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cs}")
                        for a in BUILD_AGENTS: tb_status[a["key"]]="done"
                        render_team(tb_box, BUILD_AGENTS, tb_status)
                        status.update(label="Finished", state="complete")
                    elif k == "diff": diff_payload = ev
                    elif k == "error":
                        lines.append(f"**{ev['text']}**"); status.update(label="Error", state="error")
                    render()
                return diff_payload
            st.subheader("Live activity")
            lb = st.empty()
            with st.status("Starting team lead...", expanded=True) as stt:
                payload = asyncio.run(_b(lb, stt))
            st.subheader("Changes (git diff)")
            if payload:
                st.text(payload.get("stat", ""))
                dt = payload.get("diff", "")
                if dt.strip():
                    st.code(dt, language="diff")
                    st.download_button("Download patch", data=dt,
                                    file_name="agent_changes.patch", key="dl_patch")
                else:
                    st.info("No file changes were produced.")

# ---------- TAB 2: REVIEW ----------
with tab_review:
    st.caption("Aria triages the PR and delegates to correctness, security, and test reviewers.")
    rv_box = st.empty()
    rv_status = {a["key"]: "idle" for a in REVIEW_AGENTS}
    render_team(rv_box, REVIEW_AGENTS, rv_status)

    rv_url = st.text_input("Azure DevOps PR URL",
        placeholder="https://dev.azure.com/org/project/_git/repo/pullrequest/1234", key="rv_url")
    rv_post = st.checkbox("Post review back to PR as a comment", key="rv_post")
    if st.button("Run Review team", type="primary", key="run_review"):
        if not rv_url.strip(): st.warning("Enter a PR URL.")
        elif not pat: st.warning("Enter your ADO PAT in the sidebar.")
        elif not os.environ.get("ANTHROPIC_API_KEY"): st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        else:
            try:
                with st.spinner("Fetching PR diff..."):
                    ref, bundle, diff_text = fetch_diff(rv_url)
                st.success(f"Fetched '{bundle.title}' - {len(bundle.files)} file(s).")
                with st.expander("Show fetched diff"): st.code(diff_text, language="diff")
                st.subheader("Review activity")
                lb = st.empty()
                with st.status("Starting review lead...", expanded=True) as stt:
                    review_md = asyncio.run(drive_diff_team(
                        run_review, diff_text, REVIEW_AGENTS, lb, stt, rv_box, rv_status, "review_markdown"))
                if review_md:
                    st.subheader("Consolidated review")
                    st.markdown(review_md)
                    st.download_button("Download review", data=review_md,
                                    file_name=f"review_PR_{ref.pr_id}.md", key="dl_review")
                    if rv_post:
                        with st.spinner("Posting comment..."):
                            ok = ADOClient(pat).post_comment(ref, review_md)
                        st.success("Posted.") if ok else st.error("Could not post (PAT needs Read & Write).")
            except Exception as exc:
                st.error(f"{type(exc).__name__}: {exc}")

# ---------- TAB 3: RELEASE ----------
with tab_release:
    st.caption("Aria runs a go/no-go gate: compatibility, coverage, rollback, and ops readiness. "
               "Pulls real test-execution status from Azure DevOps.")
    gt_box = st.empty()
    gt_status = {a["key"]: "idle" for a in GATE_AGENTS}
    render_team(gt_box, GATE_AGENTS, gt_status)

    gt_url = st.text_input("Azure DevOps PR URL",
        placeholder="https://dev.azure.com/org/project/_git/repo/pullrequest/1234", key="gt_url")
    gt_post = st.checkbox("Post readiness report back to PR as a comment", key="gt_post")
    if st.button("Run Release gate", type="primary", key="run_gate"):
        if not gt_url.strip(): st.warning("Enter a PR URL.")
        elif not pat: st.warning("Enter your ADO PAT in the sidebar.")
        elif not os.environ.get("ANTHROPIC_API_KEY"): st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        else:
            try:
                with st.spinner("Fetching PR diff..."):
                    ref, bundle, diff_text = fetch_diff(gt_url)
                st.success(f"Fetched '{bundle.title}' - {len(bundle.files)} file(s).")

                # --- real test-execution status from ADO ---
                with st.spinner("Checking test execution status in Azure DevOps..."):
                    try:
                        ts = ADOClient(pat).pr_test_status(ref)
                    except Exception as te:
                        ts = {"status": "unknown", "detail": f"Could not fetch test status: {te}",
                              "total": 0, "passed": 0, "failed": 0, "runs": 0}
                ts_text = (f"status={ts['status']} | runs={ts['runs']} | "
                           f"passed={ts['passed']}/{ts['total']} | failed={ts['failed']}\n"
                           f"{ts['detail']}")
                _badge = {
                    "passed": ("✅ Tests passed", st.success),
                    "failed": ("❌ Tests failed — gate should block", st.error),
                    "not_executed": ("⛔ Tests never executed for this change — gate should block", st.error),
                    "in_progress": ("⏳ Tests still running — gate cannot pass yet", st.warning),
                    "build_only": ("⚠️ Build succeeded but no test results published to ADO", st.warning),
                    "unknown": ("❔ Test status unknown", st.info),
                }
                label, fn = _badge.get(ts["status"], _badge["unknown"])
                fn(f"{label}  ·  {ts['detail']}")

                with st.expander("Show fetched diff"): st.code(diff_text, language="diff")
                st.subheader("Gate activity")
                lb = st.empty()

                async def _g(log_box, status):
                    lines, rep = [], ""
                    gt_status["lead"] = "active"; render_team(gt_box, GATE_AGENTS, gt_status)
                    def render(): log_box.markdown("\n\n".join(lines[-200:]))
                    async for ev in run_gate(diff_text, ts_text):
                        k = ev.get("kind")
                        if k == "text": lines.append(f"**{ev['who']}**\n\n{ev['text']}")
                        elif k == "tool":
                            lines.append(f"`{ev['who']} - {ev['summary']}`")
                            status.update(label=ev["summary"])
                            advance_cards(gt_status, GATE_AGENTS, ev["summary"])
                            render_team(gt_box, GATE_AGENTS, gt_status)
                        elif k == "task": lines.append(f"`{ev['subtype']}` {ev['description']}")
                        elif k == "result":
                            c = ev.get("cost"); cs = f"${c:.4f}" if isinstance(c,(int,float)) else "n/a"
                            lines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cs}")
                            rep = ev.get("report_markdown", "")
                            for a in GATE_AGENTS: gt_status[a["key"]]="done"
                            render_team(gt_box, GATE_AGENTS, gt_status)
                            status.update(label="Complete", state="complete")
                        elif k == "error":
                            lines.append(f"**Error:** {ev['text']}"); status.update(label="Error", state="error")
                        render()
                    return rep

                with st.status("Starting release lead...", expanded=True) as stt:
                    report_md = asyncio.run(_g(lb, stt))
                if report_md:
                    scorecard_md, summary_md = split_release_summary(report_md)

                    st.subheader("Release readiness scorecard")
                    st.markdown(scorecard_md)

                    if summary_md:
                        st.divider()
                        st.subheader("📋 Release summary")
                        st.caption("Ready to paste into a change record or release ticket.")
                        with st.container(border=True):
                            st.markdown(summary_md)
                        st.code(summary_md, language="markdown")  # copy-friendly block
                        st.download_button("Download release summary", data=summary_md,
                                        file_name=f"release_summary_PR_{ref.pr_id}.md",
                                        key="dl_summary", use_container_width=True)

                    st.download_button("Download full report", data=report_md,
                                    file_name=f"release_gate_PR_{ref.pr_id}.md", key="dl_gate")
                    if gt_post:
                        with st.spinner("Posting report..."):
                            ok = ADOClient(pat).post_comment(ref, report_md)
                        st.success("Posted.") if ok else st.error("Could not post (PAT needs Read & Write).")
            except Exception as exc:
                st.error(f"{type(exc).__name__}: {exc}")

# ---------- TAB 4: CAPABILITIES (MCP + Skills) ----------
with tab_caps:
    st.caption("One agent, two SDK capabilities: it calls in-process MCP tools "
               "(enterprise standards + ticket lookup) and invokes a project "
               "Skill (release-readiness checklist) to assess a change.")

    with st.expander("What this tab demonstrates", expanded=False):
        st.markdown(
            "- **MCP integration**: an in-process MCP server (`enterprise`) exposes "
            "two custom tools - `lookup_coding_standard` and `fetch_ticket`. "
            "Watch for `MCP tool: ...` lines in the activity log.\n"
            "- **Skills**: a real project Skill in `.claude/skills/"
            "release-readiness-checklist/` is loaded via `setting_sources` and "
            "invoked autonomously. Watch for the `Skill: ...` line.\n\n"
            "No external server or credentials needed - the MCP server runs "
            "in-process."
        )

    # default skills dir = ./demo_skills (ships alongside the app); it must
    # contain .claude/skills/. Editable in case you relocate it.
    default_skills = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_skills")
    skills_dir = st.text_input("Skills project dir (contains .claude/skills/)",
                            value=default_skills, key="skills_dir")

    cap_diff = st.text_area(
        "Change / PR diff to assess", height=200, key="cap_diff",
        value=(
            "PR #501: Add caching layer + DB index (ticket AB-1024)\n\n"
            "### /src/cache.py  [add]\n--- NEW FILE CONTENT ---\n"
            "import logging\n"
            "logger = logging.getLogger(__name__)\n"
            "API_KEY = 'sk-test-hardcoded-123'  # used to auth to cache service\n"
            "def get(key):\n"
            "    logger.info('cache lookup for %s with key %s', key, API_KEY)\n"
            "    return _store.get(key)\n\n"
            "### /migrations/007_add_index.sql  [add]\n--- NEW FILE CONTENT ---\n"
            "DROP INDEX IF EXISTS idx_orders_old;\n"
            "CREATE INDEX idx_orders_customer ON orders(customer_id);\n"
        ))

    if st.button("Run Capabilities demo", type="primary", key="run_caps"):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        elif not os.path.isdir(os.path.join(skills_dir, ".claude", "skills")):
            st.error(f"No .claude/skills/ found under {skills_dir}. "
                     "Make sure the demo_skills folder is next to app_main.py.")
        else:
            lines, report_md = [], ""
            st.subheader("Agent activity")
            lb = st.empty()

            async def _c(log_box, status):
                def render(): log_box.markdown("\n\n".join(lines[-200:]))
                rep = ""
                async for ev in run_capability(cap_diff, skills_dir):
                    k = ev.get("kind")
                    if k == "text":
                        lines.append(f"**{ev['who']}**\n\n{ev['text']}")
                    elif k == "tool":
                        lines.append(f"`{ev['summary']}`")
                        status.update(label=ev["summary"])
                    elif k == "task":
                        lines.append(f"`{ev['subtype']}` {ev['description']}")
                    elif k == "result":
                        c = ev.get("cost"); cs = f"${c:.4f}" if isinstance(c,(int,float)) else "n/a"
                        lines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cs}")
                        rep = ev.get("report_markdown", "")
                        status.update(label="Complete", state="complete")
                    elif k == "error":
                        lines.append(f"**Error:** {ev['text']}")
                        status.update(label="Error", state="error")
                    render()
                return rep

            with st.status("Starting capability agent...", expanded=True) as stt:
                report_md = asyncio.run(_c(lb, stt))

            if report_md:
                st.subheader("Readiness assessment")
                st.markdown(report_md)
                st.download_button("Download assessment", data=report_md,
                                file_name="capabilities_assessment.md", key="dl_caps")

    # ---- Context7 (external MCP) docs-check sub-demo ----
    st.markdown("---")
    st.markdown("#### Live docs check via Context7 (external MCP server)")
    st.caption("A second, external MCP server: the agent identifies the library "
               "your code uses and pulls CURRENT docs from Context7 to flag "
               "deprecated or wrong-version API usage. This is the Build Faster "
               "story - write against the real API, not stale training data.")

    cap_code = st.text_area(
        "Code snippet to check against current docs", height=170, key="cap_code",
        value=(
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n\n"
            "@app.on_event('startup')\n"
            "async def startup():\n"
            "    await connect_db()\n\n"
            "@app.get('/items/{id}')\n"
            "def read_item(id: int):\n"
            "    return {'id': id}\n"
        ),
        help="The default uses FastAPI's deprecated on_event startup hook - "
             "Context7 should flag the current lifespan approach.")

    if st.button("Run Context7 docs check", type="secondary", key="run_docs"):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        else:
            dlines, docs_md = [], ""
            st.subheader("Docs-check activity")
            dlb = st.empty()

            async def _d(log_box, status):
                def render(): log_box.markdown("\n\n".join(dlines[-200:]))
                rep = ""
                async for ev in run_docs_check(cap_code):
                    k = ev.get("kind")
                    if k == "text":
                        dlines.append(f"**{ev['who']}**\n\n{ev['text']}")
                    elif k == "tool":
                        dlines.append(f"`{ev['summary']}`")
                        status.update(label=ev["summary"])
                    elif k == "task":
                        dlines.append(f"`{ev['subtype']}` {ev['description']}")
                    elif k == "result":
                        c = ev.get("cost"); cs = f"${c:.4f}" if isinstance(c,(int,float)) else "n/a"
                        dlines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cs}")
                        rep = ev.get("report_markdown", "")
                        status.update(label="Complete", state="complete")
                    elif k == "error":
                        dlines.append(f"**Error:** {ev['text']}")
                        status.update(label="Error", state="error")
                    render()
                return rep

            with st.status("Connecting to Context7...", expanded=True) as dstt:
                docs_md = asyncio.run(_d(dlb, dstt))
            if docs_md:
                st.subheader("Docs-check report")
                st.markdown(docs_md)

    # ---- Local SonarQube rules check (in-process MCP, reads repo rules file) ----
    st.markdown("---")
    st.markdown("#### Local SonarQube rules check (in-process MCP)")
    st.caption("The agent reads the repo's own Sonar quality profile via an "
               "in-process MCP tool and checks code against the team's configured "
               "rules + quality gate. Fully local — no SonarQube server needed.")

    sonar_repo = st.text_input("Repo dir containing sonar/sonar-rules.json",
                            value=default_skills, key="sonar_repo",
                            help="Defaults to the demo_skills folder, which ships a "
                                 "sample sonar/sonar-rules.json.")
    sonar_code = st.text_area(
        "Code to check against the Sonar ruleset", height=160, key="sonar_code",
        value=(
            "import hashlib\n\n"
            "DB_PASSWORD = \"prod-pass-9981\"   # connect to users db\n\n"
            "def get_user(name):\n"
            "    h = hashlib.md5(name.encode()).hexdigest()\n"
            "    return db.execute(\"SELECT * FROM users WHERE name='\" + name + \"'\")\n"
        ),
        help="Default trips several rules: hardcoded credential (BLOCKER), weak "
             "crypto MD5 (CRITICAL), and SQL injection (BLOCKER).")

    if st.button("Run Sonar rules check", type="secondary", key="run_sonar"):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            st.error("Set ANTHROPIC_API_KEY in the sidebar.")
        elif not os.path.isfile(os.path.join(sonar_repo, "sonar", "sonar-rules.json")):
            st.error(f"No sonar/sonar-rules.json found under {sonar_repo}.")
        else:
            slines = []
            st.subheader("Sonar-check activity")
            slb = st.empty()

            async def _s(log_box, status):
                def render(): log_box.markdown("\n\n".join(slines[-200:]))
                rep = ""
                async for ev in run_sonar_check(sonar_code, sonar_repo):
                    k = ev.get("kind")
                    if k == "text":
                        slines.append(f"**{ev['who']}**\n\n{ev['text']}")
                    elif k == "tool":
                        slines.append(f"`{ev['summary']}`")
                        status.update(label=ev["summary"])
                    elif k == "task":
                        slines.append(f"`{ev['subtype']}` {ev['description']}")
                    elif k == "result":
                        c = ev.get("cost"); cs = f"${c:.4f}" if isinstance(c,(int,float)) else "n/a"
                        slines.append(f"---\n**Done** - turns: {ev.get('turns')} - cost: {cs}")
                        rep = ev.get("report_markdown", "")
                        status.update(label="Complete", state="complete")
                    elif k == "error":
                        slines.append(f"**Error:** {ev['text']}")
                        status.update(label="Error", state="error")
                    render()
                return rep

            with st.status("Reading local Sonar rules...", expanded=True) as sstt:
                sonar_md = asyncio.run(_s(slb, sstt))
            if sonar_md:
                st.subheader("Sonar rules report")
                st.markdown(sonar_md)