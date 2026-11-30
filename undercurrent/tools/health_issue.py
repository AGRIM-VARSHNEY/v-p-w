"""Open, update or close the GitHub issue that tracks Undercurrent's data health.

Run by the scheduled workflow after every build:

    python tools/health_issue.py dist/health.json

Needs GITHUB_TOKEN (issues: write) and GITHUB_REPOSITORY; GITHUB_SERVER_URL and GITHUB_RUN_ID
are used to link the run. Uses only the standard library.

  failed   -> open an issue labelled `undercurrent-health`, or comment on the open one
  degraded -> comment on the open issue if one exists (staleness alone does not open an issue)
  ok       -> close the open issue with a recovery comment
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

LABEL = "undercurrent-health"
TITLE = "Undercurrent: data sources failing"


def decide(status: str, has_open_issue: bool) -> str:
    if status == "failed":
        return "comment" if has_open_issue else "open"
    if status == "degraded":
        return "comment" if has_open_issue else "none"
    return "close" if has_open_issue else "none"


def _gh(method: str, path: str, body: dict | None = None):
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(
        f"{api}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "undercurrent-health"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def main(path: str) -> int:
    report = Path(path)
    if report.exists():
        status = json.loads(report.read_text())["status"]
        md = (report.with_suffix(".md")).read_text()
    else:
        status, md = "failed", "**The build stopped before it wrote a health report.** See the workflow log.\n"
    repo = os.environ["GITHUB_REPOSITORY"]
    run = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    body = f"{md}\n[Workflow run]({run})\n\n_Posted automatically by the Undercurrent workflow._\n"
    open_issues = _gh("GET", f"/repos/{repo}/issues?state=open&labels={LABEL}&per_page=1") or []
    action = decide(status, bool(open_issues))
    print(f"health={status} open_issue={bool(open_issues)} action={action}")
    if action == "open":
        _gh("POST", f"/repos/{repo}/issues", {"title": TITLE, "body": body, "labels": [LABEL]})
    elif action == "comment":
        _gh("POST", f"/repos/{repo}/issues/{open_issues[0]['number']}/comments", {"body": body})
    elif action == "close":
        n = open_issues[0]["number"]
        _gh("POST", f"/repos/{repo}/issues/{n}/comments", {"body": f"Recovered: all sources fetched.\n\n{body}"})
        _gh("PATCH", f"/repos/{repo}/issues/{n}", {"state": "closed", "state_reason": "completed"})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "dist/health.json"))
