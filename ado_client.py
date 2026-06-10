"""
ado_client.py
-------------
Minimal Azure DevOps REST client for PR review.

Given an ADO pull-request URL and a PAT, it:
  1. parses org / project / repo / pr id from the URL
  2. fetches PR metadata (title, description, branches, author)
  3. finds the latest iteration and lists its changed files
  4. pulls before/after content for each changed file

PAT needs the **Code (Read)** scope.

Supported URL shapes:
  https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{id}
  https://{org}.visualstudio.com/{project}/_git/{repo}/pullrequest/{id}
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse, unquote

import requests

API = "7.1"
TIMEOUT = 30
MAX_FILE_BYTES = 60_000
MAX_FILES = 40


@dataclass
class PRRef:
    org: str
    project: str
    repo: str
    pr_id: int
    base_url: str


@dataclass
class FileDiff:
    path: str
    change_type: str
    before: str = ""
    after: str = ""
    note: str = ""


@dataclass
class PRBundle:
    ref: PRRef
    title: str
    description: str
    source_branch: str
    target_branch: str
    author: str
    status: str
    files: list = field(default_factory=list)


def parse_pr_url(url: str) -> PRRef:
    u = urlparse(url.strip())
    host = u.netloc.lower()
    parts = [unquote(p) for p in u.path.split("/") if p]

    try:
        gi = parts.index("_git")
    except ValueError:
        raise ValueError("URL does not look like an ADO Git PR URL (no '_git').")

    repo = parts[gi + 1]
    pr_id = None
    for i, p in enumerate(parts):
        if p.lower() in ("pullrequest", "pullrequests") and i + 1 < len(parts):
            m = re.search(r"\d+", parts[i + 1])
            if m:
                pr_id = int(m.group())
                break
    if pr_id is None:
        raise ValueError("Could not find the pull-request id in the URL.")

    if host.endswith(".visualstudio.com"):
        org = host.split(".")[0]
        project = parts[gi - 1]
        base_url = f"https://{org}.visualstudio.com"
    else:
        org = parts[0]
        project = parts[gi - 1]
        base_url = f"https://dev.azure.com/{org}"

    return PRRef(org=org, project=project, repo=repo, pr_id=pr_id, base_url=base_url)


class ADOClient:
    def __init__(self, pat: str):
        if not pat:
            raise ValueError("An Azure DevOps PAT is required (Code: Read scope).")
        token = base64.b64encode(f":{pat}".encode()).decode()
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Basic {token}"})

    def _get(self, url, params=None):
        p = {"api-version": API}
        if params:
            p.update(params)
        r = self.s.get(url, params=p, timeout=TIMEOUT)
        if r.status_code == 401:
            raise PermissionError("ADO returned 401 - check the PAT and its Code scope.")
        if r.status_code == 404:
            raise FileNotFoundError(f"ADO returned 404 for {url}")
        r.raise_for_status()
        return r.json()

    def _get_text(self, url, params=None):
        p = {"api-version": API}
        if params:
            p.update(params)
        r = self.s.get(url, params=p, timeout=TIMEOUT)
        if r.status_code in (404, 409):
            return ""
        r.raise_for_status()
        return r.text

    def _repo_base(self, ref):
        return f"{ref.base_url}/{ref.project}/_apis/git/repositories/{ref.repo}"

    def fetch(self, ref):
        repo = self._repo_base(ref)
        pr = self._get(f"{repo}/pullRequests/{ref.pr_id}")
        bundle = PRBundle(
            ref=ref,
            title=pr.get("title", ""),
            description=pr.get("description", "") or "",
            source_branch=(pr.get("sourceRefName", "") or "").replace("refs/heads/", ""),
            target_branch=(pr.get("targetRefName", "") or "").replace("refs/heads/", ""),
            author=(pr.get("createdBy", {}) or {}).get("displayName", "unknown"),
            status=pr.get("status", ""),
        )
        iters = self._get(f"{repo}/pullRequests/{ref.pr_id}/iterations").get("value", [])
        if not iters:
            return bundle
        latest = iters[-1]["id"]
        changes = self._get(
            f"{repo}/pullRequests/{ref.pr_id}/iterations/{latest}/changes"
        ).get("changeEntries", [])
        src_commit = iters[-1].get("sourceRefCommit", {}).get("commitId")
        base_commit = (
            iters[-1].get("commonRefCommit", {}).get("commitId")
            or iters[-1].get("targetRefCommit", {}).get("commitId")
        )
        for ch in changes[:MAX_FILES]:
            item = ch.get("item", {}) or {}
            path = item.get("path", "")
            if not path or item.get("isFolder"):
                continue
            ctype = ch.get("changeType", "edit")
            fd = FileDiff(path=path, change_type=ctype)
            if _looks_binary(path):
                fd.note = "binary file - skipped"
                bundle.files.append(fd)
                continue
            if src_commit and ctype != "delete":
                fd.after = self._blob(repo, path, src_commit)
            if base_commit and ctype != "add":
                fd.before = self._blob(repo, path, base_commit)
            for attr in ("before", "after"):
                v = getattr(fd, attr)
                if len(v.encode("utf-8", "ignore")) > MAX_FILE_BYTES:
                    setattr(fd, attr, v[:MAX_FILE_BYTES])
                    fd.note = "large file - truncated"
            bundle.files.append(fd)
        return bundle

    def _blob(self, repo_base, path, commit):
        return self._get_text(
            f"{repo_base}/items",
            {"path": path, "versionType": "Commit", "version": commit,
             "$format": "text", "includeContent": "true"},
        )

    # ----- test-execution status for a PR (for the release gate) -------------
    def pr_source_commit(self, ref):
        """The latest-iteration source commit id for the PR (what CI builds)."""
        repo = self._repo_base(ref)
        iters = self._get(f"{repo}/pullRequests/{ref.pr_id}/iterations").get("value", [])
        if not iters:
            return None
        return iters[-1].get("sourceRefCommit", {}).get("commitId")

    def pr_source_branch(self, ref):
        """The PR's source branch (e.g. 'dev-feature-x'), without refs/heads/."""
        repo = self._repo_base(ref)
        pr = self._get(f"{repo}/pullRequests/{ref.pr_id}")
        return (pr.get("sourceRefName", "") or "").replace("refs/heads/", "")

    def _recent_builds(self, ref, top=50):
        base = f"{ref.base_url}/{ref.project}/_apis/build/builds"
        return self._get(base, {"$top": str(top),
                                "queryOrder": "finishTimeDescending"}).get("value", [])

    def builds_for_commit(self, ref, commit):
        """Builds whose sourceVersion matches the commit exactly (newest first)."""
        if not commit:
            return []
        out = []
        for b in self._recent_builds(ref):
            if (b.get("sourceVersion") or "").lower() == commit.lower():
                out.append(b)
        return out

    def builds_for_branch(self, ref, branch, completed_only=True):
        """Most-recent builds for a source branch (newest first).
        Fallback when no build matches the exact commit - enterprise pipelines
        often build the branch (dev*/qa*) rather than the exact PR commit."""
        if not branch:
            return []
        want = f"refs/heads/{branch}".lower()
        out = []
        for b in self._recent_builds(ref):
            bsrc = (b.get("sourceBranch") or "").lower()
            if bsrc == want or bsrc.endswith("/" + branch.lower()):
                if completed_only and (b.get("status") or "").lower() != "completed":
                    continue
                out.append(b)
        return out

    def find_builds(self, ref, commit, branch):
        """Try exact commit first; fall back to the PR's source branch.
        Returns (builds, how) where how is 'commit' | 'branch' | 'none'."""
        builds = self.builds_for_commit(ref, commit)
        if builds:
            return builds, "commit"
        builds = self.builds_for_branch(ref, branch)
        if builds:
            return builds, "branch"
        return [], "none"

    def test_runs_for_build(self, ref, build):
        """Test runs associated with a build."""
        build_uri = build.get("uri") or f"vstfs:///Build/Build/{build.get('id')}"
        base = f"{ref.base_url}/{ref.project}/_apis/test/runs"
        return self._get(base, {"buildUri": build_uri}).get("value", [])

    def pr_test_status(self, ref):
        """
        Resolve a PR's test-execution status for the release gate.

        Returns a dict:
          {status, total, passed, failed, runs, found_by, detail}
        status is one of:
          - not_executed : no build found at all -> gate FAIL
          - in_progress  : build/tests still running -> gate WARN
          - failed       : at least one test failed -> gate FAIL
          - passed       : completed run(s) exist and nothing failed -> PASS
          - build_only   : a build exists & succeeded but published no test runs
                           (common with enterprise/template pipelines) -> gate WARN
        found_by is 'commit' | 'branch' | 'none' so the UI can show how the
        build was matched.
        """
        commit = self.pr_source_commit(ref)
        branch = self.pr_source_branch(ref)
        if not commit and not branch:
            return {"status": "unknown", "total": 0, "passed": 0, "failed": 0,
                    "runs": 0, "found_by": "none",
                    "detail": "Could not resolve PR source commit or branch."}

        builds, found_by = self.find_builds(ref, commit, branch)
        if not builds:
            return {"status": "not_executed", "total": 0, "passed": 0, "failed": 0,
                    "runs": 0, "found_by": "none",
                    "detail": (f"No build found for commit {commit[:8] if commit else '?'} "
                               f"or branch '{branch}'. The change does not appear to "
                               "have been built/tested.")}

        match_note = (f"commit {commit[:8]}" if found_by == "commit"
                      else f"branch '{branch}' (latest completed build)")

        total = passed = failed = run_count = 0
        any_incomplete = False
        builds_used = builds[:5]
        for b in builds_used:
            if (b.get("status") or "").lower() != "completed":
                any_incomplete = True
            for run in self.test_runs_for_build(ref, b):
                run_count += 1
                state = (run.get("state") or "").lower()
                if state not in ("completed", "needsinvestigation", "aborted"):
                    any_incomplete = True
                total += int(run.get("totalTests") or 0)
                passed += int(run.get("passedTests") or 0)
                failed_ct = int(run.get("unanalyzedTests") or 0)
                if failed_ct == 0:
                    failed_ct = max(0, int(run.get("totalTests") or 0)
                                    - int(run.get("passedTests") or 0)
                                    - int(run.get("notApplicableTests") or 0))
                failed += failed_ct

        # No test runs published -> fall back to build RESULT, don't cry "untested".
        if run_count == 0:
            results = [(b.get("result") or "").lower() for b in builds_used]
            statuses = [(b.get("status") or "").lower() for b in builds_used]
            if any(st != "completed" for st in statuses):
                return {"status": "in_progress", "total": 0, "passed": 0, "failed": 0,
                        "runs": 0, "found_by": found_by,
                        "detail": f"Build for {match_note} is still running. "
                                  "Gate cannot pass yet."}
            if any(r in ("failed", "partiallysucceeded") for r in results):
                return {"status": "failed", "total": 0, "passed": 0, "failed": 0,
                        "runs": 0, "found_by": found_by,
                        "detail": f"Build for {match_note} did not succeed "
                                  f"(result: {', '.join(results)})."}
            return {"status": "build_only", "total": 0, "passed": 0, "failed": 0,
                    "runs": 0, "found_by": found_by,
                    "detail": (f"Build for {match_note} succeeded, but no test runs "
                               "were published to Azure DevOps. Cannot confirm tests "
                               "ran from the published results.")}

        if failed > 0:
            status = "failed"
        elif any_incomplete:
            status = "in_progress"
        else:
            status = "passed"
        return {"status": status, "total": total, "passed": passed, "failed": failed,
                "runs": run_count, "found_by": found_by,
                "detail": (f"{run_count} test run(s) across {len(builds_used)} build(s) "
                           f"for {match_note}: {passed}/{total} passed, {failed} failed.")}

    def post_comment(self, ref, markdown):
        repo = self._repo_base(ref)
        url = f"{repo}/pullRequests/{ref.pr_id}/threads"
        body = {"comments": [{"parentCommentId": 0, "commentType": 1, "content": markdown}], "status": 1}
        r = self.s.post(url, params={"api-version": API}, json=body, timeout=TIMEOUT)
        return r.status_code in (200, 201)


def _looks_binary(path):
    bins = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".gz", ".jar",
            ".dll", ".exe", ".so", ".woff", ".woff2", ".ico", ".bin", ".lock")
    return path.lower().endswith(bins)


def render_diff_for_prompt(bundle, max_total_chars=180_000, per_file_chars=8_000):
    """
    Render the PR as text for the agent prompt, with a HARD total budget so the
    prompt can never exceed the model's context window.

    - per_file_chars: max chars shown per file side (before/after) - rest elided.
    - max_total_chars: once the running total hits this, remaining files are
      listed by name only. ~180k chars is a safe budget for large-context models;
      lower it if you still hit limits.
    """
    head = [
        f"PR #{bundle.ref.pr_id}: {bundle.title}",
        f"Author: {bundle.author} | {bundle.source_branch} -> {bundle.target_branch}",
        "", "Description:", (bundle.description or "(none)")[:2000], "",
        f"Changed files: {len(bundle.files)}", "=" * 60,
    ]
    lines = list(head)
    total = sum(len(x) + 1 for x in lines)
    omitted = []

    def clip(text):
        text = text or "(empty)"
        if len(text) > per_file_chars:
            return text[:per_file_chars] + f"\n... [truncated {len(text)-per_file_chars} chars]"
        return text

    for f in bundle.files:
        # if we're out of budget, just record the filename
        if total >= max_total_chars:
            omitted.append(f"{f.path} [{f.change_type}]")
            continue
        block = [f"\n### {f.path}  [{f.change_type}]"]
        if f.note:
            block.append(f"({f.note})")
        if f.change_type == "add":
            block += ["--- NEW FILE CONTENT ---", clip(f.after)]
        elif f.change_type == "delete":
            block += ["--- DELETED (previous content) ---", clip(f.before)]
        else:
            block += ["--- BEFORE ---", clip(f.before),
                      "--- AFTER ---", clip(f.after)]
        block_len = sum(len(x) + 1 for x in block)
        # if this single block would blow the budget, truncate it to what fits
        if total + block_len > max_total_chars:
            remaining = max(0, max_total_chars - total)
            joined = "\n".join(block)[:remaining]
            lines.append(joined + "\n... [file truncated to fit prompt budget]")
            total = max_total_chars
            continue
        lines += block
        total += block_len

    if omitted:
        lines.append("\n" + "=" * 60)
        lines.append(f"NOTE: {len(omitted)} additional changed file(s) omitted to "
                     "fit the prompt size limit. Names only:")
        lines += [f"  - {o}" for o in omitted]
        lines.append("Review focused on the files shown above; if a critical file "
                     "is in this list, re-run against a smaller PR or raise the budget.")
    return "\n".join(lines)