# CodeSwarm

**Coordinated AI agent teams across the SDLC — build, review, and release.**

CodeSwarm is a platform of multi-agent teams built on the **Claude Agent SDK**.
A lead agent (Aria) plans and verifies the work, then delegates to specialist
sub-agents. It runs as a tabbed Streamlit app:

| Tab | What it does |
|-----|--------------|
| **Build** | A user story → working code + tests, applied in place to a real git repo |
| **Review** | An Azure DevOps PR → parallel correctness / security / test review, consolidated into one verdict |
| **Release** | An Azure DevOps PR → a go/no-go gate (compatibility, coverage, rollback, ops) that reads real test status from ADO |
| **Capabilities** | Demonstrates MCP (in-process tools + external Context7 + local Sonar rules) and Skills |

Build faster. Deploy confidently. 🐝

---

## Quick start

```bash
# 1. (recommended) virtual environment — Python 3.10+ required
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 2. install dependencies
pip install -r requirements.txt

# 3. add your API key
cp .env.example .env               # then edit .env and paste your key
#    (or paste the key into the app sidebar at runtime)

# 4. run the full multi-tab app
streamlit run app_main.py
```

Open the URL Streamlit prints (usually http://localhost:8501).

---

## Requirements

- **Python 3.10+** (required by the Claude Agent SDK)
- An **Anthropic API key** (`ANTHROPIC_API_KEY`)
- For the Review and Release tabs: an **Azure DevOps Personal Access Token (PAT)**
  - **Code (Read)** — to fetch PR diffs
  - **Build (Read)** + **Test Management (Read)** — for the Release tab's real test-status check
  - **Code (Read & Write)** — only if you want to post results back to the PR
- The Capabilities tab's Context7 demo makes a live network call to
  `mcp.context7.com` (or use the commented `npx` stdio fallback, which needs Node.js)

---

## Important files

### Apps (entry points)
| File | Purpose |
|------|---------|
| `app_main.py` | **Main app** — all four tabs in one console. Run this. |
| `app_repo.py` | Standalone Build tab (repo) — optional, runs on its own |
| `app_review.py` | Standalone Review tab — optional, runs on its own |
| `app.py` | The original simple Build demo (writes to a temp folder, no repo) |

### Agent teams (backends)
| File | Purpose |
|------|---------|
| `agent_team_repo.py` | Build team — explores a repo, plans/verifies, writes code + tests in place |
| `review_team.py` | Review team — correctness / security / test reviewers + consolidating lead |
| `gate_team.py` | Release gate team — compatibility / coverage / rollback / ops gates + lead, with release summary |
| `capability_team.py` | Capabilities demos — in-process MCP tools, Context7 (external MCP), local Sonar rules, Skills |
| `agent_team.py` | Backend for the original simple `app.py` demo |

### Integration & assets
| File | Purpose |
|------|---------|
| `ado_client.py` | Azure DevOps REST client — parses PR URLs, fetches diffs, reads build/test status, posts comments |
| `demo_skills/.claude/skills/release-readiness-checklist/SKILL.md` | Sample project **Skill** loaded by the Capabilities tab |
| `demo_skills/sonar/sonar-rules.json` | Sample local **SonarQube** quality profile read by the Sonar check |
| `requirements.txt` | Pinned dependencies |
| `.env.example` | Template for your API key |

> **Note on `demo_skills/.claude/`** — the `.claude` folder is hidden (leading dot)
> but is tracked by git. If cloning and the Skills demo can't find it, ensure the
> folder was committed (`git add -f demo_skills/.claude`).

---

## How it works

Each team is a **lead agent** plus **specialist sub-agents**, orchestrated by the
Claude Agent SDK. The lead plans and verifies before delegating; the SDK handles
agent collaboration and gives each sub-agent its own isolated context. Teams reach
external systems through **MCP servers** and apply house standards through **Skills**.

- **Build**: points the agents at a real git repo (`cwd`), works on a dedicated
  branch, and shows the resulting `git diff`. The repo must be a clean checkout.
- **Review / Release**: fetch the live PR diff from Azure DevOps via `ado_client.py`,
  reason over it, and (Release) cross-check real test execution status from ADO.
- **Capabilities**: shows MCP tool calls and Skill invocations live in the activity log.

---

## Tips & troubleshooting

- **"Prompt is too long"** — the PR is large; the diff renderer caps total size,
  but for demos point at a PR with a handful of changed files for the cleanest result.
- **"401 — check the PAT"** on test status — the PAT needs **Build (Read)** and
  **Test Management (Read)** in addition to Code (Read), and must belong to the same
  ADO org as the PR URL.
- **"No build found for commit"** in Release — the gate looks for a CI build on the
  PR's commit, then falls back to the PR's branch; if neither exists it reports the
  change as untested (which is the correct, safe result).
- **Skills not loading** — the Capabilities tab needs the `demo_skills` folder next
  to the app, containing `.claude/skills/`.
- **Never commit secrets** — keep `ANTHROPIC_API_KEY` and your ADO PAT in `.env`
  (gitignored), not in source.

---

## Tech stack

Claude Agent SDK · Streamlit · Azure DevOps REST API · MCP (in-process + external) · Skills · Python 3.10+
