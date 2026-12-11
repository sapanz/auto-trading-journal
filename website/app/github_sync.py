"""Start - and watch - the "Fetch Zerodha Trades" GitHub Actions workflow from
the website: the Sync page's "Sync now" button, and the automatic weekday call
Vercel Cron makes (see vercel.json and /api/cron/sync).

The website never talks to Zerodha. Your Zerodha password and TOTP secret stay in
GitHub's Actions secrets; the website only holds a narrowly scoped GitHub token
that can start this one workflow (a fine-grained token limited to this
repository with "Actions: Read and write"). It is read from the environment on
each call and never sent to the browser or put in a message.

Configuration (environment variables):
    GITHUB_DISPATCH_TOKEN         required to start/inspect runs
    JOURNAL_GITHUB_REPO           default sapanz/auto-trading-journal
    JOURNAL_SYNC_WORKFLOW         default fetch-trades.yml
    JOURNAL_SYNC_REF              default main
    JOURNAL_SYNC_COOLDOWN_SECONDS default 60 (minimum gap between starts)
    JOURNAL_GITHUB_API_URL        default https://api.github.com (tests point it elsewhere)
"""
import math
import os
import re
from datetime import datetime, timezone

import requests

from . import settings

REPO_DEFAULT = "sapanz/auto-trading-journal"
WORKFLOW_DEFAULT = "fetch-trades.yml"
REF_DEFAULT = "main"
API_ROOT_DEFAULT = "https://api.github.com"
COOLDOWN_DEFAULT = 60
TIMEOUT_SECONDS = 10
LAST_DISPATCH_KEY = "sync_last_dispatch"


class SyncError(RuntimeError):
    """Something went wrong talking to GitHub; the message is safe to show."""


class NotConfigured(SyncError):
    pass


class CoolingDown(SyncError):
    def __init__(self, seconds: int):
        super().__init__(f"A sync was started moments ago. Try again in {seconds} second{'s' if seconds != 1 else ''}.")
        self.seconds = seconds


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def token() -> str:
    return _env("GITHUB_DISPATCH_TOKEN")


def is_configured() -> bool:
    return bool(token())


def repo() -> str:
    return _env("JOURNAL_GITHUB_REPO", REPO_DEFAULT)


def workflow() -> str:
    return _env("JOURNAL_SYNC_WORKFLOW", WORKFLOW_DEFAULT)


def ref() -> str:
    return _env("JOURNAL_SYNC_REF", REF_DEFAULT)


def api_root() -> str:
    return _env("JOURNAL_GITHUB_API_URL", API_ROOT_DEFAULT).rstrip("/")


def cooldown_seconds() -> int:
    try:
        return max(0, int(_env("JOURNAL_SYNC_COOLDOWN_SECONDS", str(COOLDOWN_DEFAULT))))
    except ValueError:
        return COOLDOWN_DEFAULT


def actions_url() -> str:
    """GitHub's own "Run workflow" page - the no-token fallback."""
    return f"https://github.com/{repo()}/actions/workflows/{workflow()}"


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "trading-journal",
    }


def _explain(status: int) -> str:
    """A plain-English reason for a GitHub error status. Never includes the
    response body or the token."""
    return {
        401: "GitHub rejected the token (it may have expired or be mistyped).",
        403: "The token isn't allowed to do that - it needs \"Actions: Read and write\" on this repository (or GitHub is rate-limiting it).",
        404: f"GitHub can't find {repo()} / {workflow()}, or the token can't see that repository.",
        422: f"GitHub refused the request - check the workflow has a workflow_dispatch trigger and that the branch '{ref()}' exists.",
    }.get(status, f"GitHub answered with an unexpected status ({status}).")


def _require_token() -> None:
    if not is_configured():
        raise NotConfigured("Sync-from-the-website isn't set up yet: add GITHUB_DISPATCH_TOKEN to the site's environment variables.")


def dispatch() -> None:
    """Ask GitHub to start the workflow now. Returns None on success (GitHub
    answers 204 and starts the run within seconds), raises SyncError otherwise."""
    _require_token()
    url = f"{api_root()}/repos/{repo()}/actions/workflows/{workflow()}/dispatches"
    try:
        resp = requests.post(url, headers=_headers(), json={"ref": ref()}, timeout=TIMEOUT_SECONDS)
    except requests.RequestException:
        raise SyncError("Couldn't reach GitHub. Try again in a minute.") from None
    if resp.status_code != 204:
        raise SyncError(_explain(resp.status_code))


def _get(path: str):
    _require_token()
    try:
        resp = requests.get(f"{api_root()}{path}", headers=_headers(), timeout=TIMEOUT_SECONDS)
    except requests.RequestException:
        raise SyncError("Couldn't reach GitHub. Try again in a minute.") from None
    if resp.status_code != 200:
        raise SyncError(_explain(resp.status_code))
    return resp


def recent_runs(limit: int = 6) -> list[dict]:
    """The latest runs of the workflow (scheduled, manual or button), newest first."""
    data = _get(f"/repos/{repo()}/actions/workflows/{workflow()}/runs?per_page={int(limit)}").json()
    return [{
        "id": r["id"], "number": r.get("run_number"), "event": r.get("event"), "status": r.get("status"),
        "conclusion": r.get("conclusion"), "createdAt": r.get("created_at"), "updatedAt": r.get("updated_at"),
        "url": r.get("html_url"),
    } for r in data.get("workflow_runs", [])]


_FETCHED = re.compile(r"Fetched (\d+) trade")
_IMPORTED = re.compile(r"'imported': (\d+)")
_SKIPPED = re.compile(r"'skipped': (\d+)")


def parse_run_log(text: str) -> dict | None:
    """What a run did, from its log: {"fetched", "imported", "skipped"} (imported
    and skipped are 0 when nothing was posted). None if the log has no result line."""
    m = _FETCHED.search(text)
    if not m:
        return None
    imported, skipped = _IMPORTED.search(text), _SKIPPED.search(text)
    return {"fetched": int(m.group(1)), "imported": int(imported.group(1)) if imported else 0,
            "skipped": int(skipped.group(1)) if skipped else 0}


def run_result(run_id: int) -> dict | None:
    """Best-effort: read the finished run's log for how many trades it fetched
    and imported. None if anything about that isn't available."""
    try:
        jobs = _get(f"/repos/{repo()}/actions/runs/{int(run_id)}/jobs").json().get("jobs") or []
        if not jobs:
            return None
        log = _get(f"/repos/{repo()}/actions/jobs/{int(jobs[0]['id'])}/logs")
    except (SyncError, KeyError, ValueError):
        return None
    return parse_run_log(log.text)


def seconds_until_allowed(db) -> int:
    """Seconds left before another start is allowed (0 = go ahead)."""
    last = settings.get_setting(db, LAST_DISPATCH_KEY, "")
    if not last:
        return 0
    try:
        started = datetime.fromisoformat(last)
    except ValueError:
        return 0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    left = cooldown_seconds() - (datetime.now(timezone.utc) - started).total_seconds()
    return math.ceil(left) if left > 0 else 0


def start(db) -> None:
    """Start a sync unless one was started within the cooldown. The cooldown is
    only consumed when GitHub accepted the request, so a failure can be retried
    straight away."""
    _require_token()
    wait = seconds_until_allowed(db)
    if wait:
        raise CoolingDown(wait)
    dispatch()
    settings.set_setting(db, LAST_DISPATCH_KEY, datetime.now(timezone.utc).isoformat())
