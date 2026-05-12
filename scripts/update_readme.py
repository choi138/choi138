#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import parse, request
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"

USERNAME = os.getenv("GITHUB_USERNAME", "choi138")
DEFAULT_EXCLUDED_OWNERS = f"{USERNAME},silviahealth"
EXCLUDED_OWNERS = {
    owner.strip().lower()
    for owner in os.getenv("EXCLUDED_OWNERS", DEFAULT_EXCLUDED_OWNERS).split(",")
    if owner.strip()
}
EXCLUDE_USER_ORGS = os.getenv("EXCLUDE_USER_ORGS", "true").lower() not in {"0", "false", "no"}
MERGED_ONLY = os.getenv("OSS_MERGED_ONLY", "true").lower() not in {"0", "false", "no"}
MIN_OSS_STARS = int(os.getenv("MIN_OSS_STARS", "50"))
MAX_OSS_REPOS = int(os.getenv("MAX_OSS_REPOS", "0"))
TAGLINE = "mostly making things. sometimes making them useful."


@dataclass
class RepoTrace:
    name_with_owner: str
    prs: int = 0
    commits: int = 0


def get_token() -> str:
    for name in ("GH_STATS_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        token = os.getenv(name)
        if token:
            return token

    try:
        token = subprocess.check_output(
            ["gh", "auth", "token"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        token = ""

    if not token:
        raise RuntimeError("Set GITHUB_TOKEN or install/login with gh.")

    return token


TOKEN = get_token()


def github_json(url: str, *, method: str = "GET", data: dict[str, Any] | None = None) -> Any:
    body = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "choi138-readme-updater",
    }

    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = request.Request(url, data=body, headers=headers, method=method)

    for attempt in range(3):
        try:
            with request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            reset = exc.headers.get("x-ratelimit-reset")
            remaining = exc.headers.get("x-ratelimit-remaining")
            if exc.code in {403, 429} and remaining == "0" and reset:
                wait_for = max(0, int(reset) - int(time.time())) + 2
                time.sleep(min(wait_for, 120))
                continue
            if attempt == 2:
                detail = exc.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"GitHub API failed: {exc.code} {detail}") from exc
            time.sleep(2**attempt)

    raise RuntimeError("GitHub API failed after retries.")


def graphql(query: str, variables: dict[str, Any]) -> Any:
    payload = github_json(
        "https://api.github.com/graphql",
        method="POST",
        data={"query": query, "variables": variables},
    )
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"], indent=2))
    return payload["data"]


def parse_github_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def format_number(value: int) -> str:
    return f"{value:,}"


def github_user() -> dict[str, Any]:
    return github_json(f"https://api.github.com/users/{USERNAME}")


def github_orgs() -> set[str]:
    if not EXCLUDE_USER_ORGS:
        return set()

    orgs: set[str] = set()
    page = 1
    while True:
        params = parse.urlencode({"per_page": 100, "page": page})
        items = github_json(f"https://api.github.com/users/{USERNAME}/orgs?{params}")
        if not items:
            return orgs

        orgs.update(item["login"].lower() for item in items)
        page += 1


def owned_repo_stars() -> int:
    stars = 0
    page = 1
    while True:
        params = parse.urlencode(
            {"type": "owner", "per_page": 100, "page": page, "sort": "full_name"}
        )
        repos = github_json(f"https://api.github.com/users/{USERNAME}/repos?{params}")
        if not repos:
            return stars

        for repo in repos:
            if not repo.get("fork"):
                stars += int(repo.get("stargazers_count", 0))

        page += 1


def search_api(endpoint: str, query: str, page: int = 1) -> dict[str, Any]:
    params = parse.urlencode(
        {
            "q": query,
            "per_page": 100,
            "page": page,
        }
    )
    return github_json(f"https://api.github.com/{endpoint}?{params}")


def search_total_count(endpoint: str, query: str) -> int:
    return int(search_api(endpoint, query, page=1)["total_count"])


def search_items(
    endpoint: str,
    terms: list[str],
    date_qualifier: str,
    start: date,
    end: date,
) -> list[dict[str, Any]]:
    query = " ".join([*terms, f"{date_qualifier}:{start.isoformat()}..{end.isoformat()}"])
    first_page = search_api(endpoint, query, page=1)
    total = int(first_page["total_count"])

    if total > 1000 and start < end:
        midpoint = start + timedelta(days=(end - start).days // 2)
        return search_items(endpoint, terms, date_qualifier, start, midpoint) + search_items(
            endpoint,
            terms,
            date_qualifier,
            midpoint + timedelta(days=1),
            end,
        )

    items = list(first_page["items"])
    max_page = min(10, math.ceil(total / 100))
    for page in range(2, max_page + 1):
        items.extend(search_api(endpoint, query, page=page)["items"])

    return items


def search_pr_items(start: date, end: date) -> list[dict[str, Any]]:
    terms = [f"author:{USERNAME}", "is:pr", "is:public"]
    if MERGED_ONLY:
        terms.append("is:merged")

    return search_items("search/issues", terms, "created", start, end)


def repo_name_from_api_url(url: str) -> str:
    parts = url.rstrip("/").split("/")
    return f"{parts[-2]}/{parts[-1]}"


def pull_request_commits(pull_request_url: str) -> int:
    pull = github_json(pull_request_url)
    return int(pull.get("commits", 0))


def repo_metadata(name_with_owner: str) -> dict[str, Any] | None:
    try:
        return github_json(f"https://api.github.com/repos/{name_with_owner}")
    except RuntimeError:
        return None


def is_library_trace(name_with_owner: str) -> bool:
    repo = repo_metadata(name_with_owner)
    if not repo:
        return MIN_OSS_STARS <= 0

    if repo.get("fork") or repo.get("private"):
        return False

    return int(repo.get("stargazers_count", 0)) >= MIN_OSS_STARS


def open_source_traces(created_at: datetime, excluded_owners: set[str]) -> dict[str, RepoTrace]:
    start = created_at.date()
    end = datetime.now(timezone.utc).date()
    traces: dict[str, RepoTrace] = defaultdict(lambda: RepoTrace(""))
    library_repos: dict[str, bool] = {}

    for item in search_pr_items(start, end):
        name_with_owner = repo_name_from_api_url(item["repository_url"])
        owner = name_with_owner.split("/", 1)[0].lower()
        if owner in excluded_owners:
            continue
        if name_with_owner not in library_repos:
            library_repos[name_with_owner] = is_library_trace(name_with_owner)
        if not library_repos[name_with_owner]:
            continue

        trace = traces[name_with_owner]
        trace.name_with_owner = name_with_owner
        trace.prs += 1
        trace.commits += pull_request_commits(item["pull_request"]["url"])

    return dict(traces)


def total_activity(created_at: datetime) -> tuple[Counter[str], set[str]]:
    start = created_at.date()
    end = datetime.now(timezone.utc).date()
    totals: Counter[str] = Counter()
    repos: set[str] = set()

    totals["commits"] = search_total_count("search/commits", f"author:{USERNAME}")
    totals["prs"] = search_total_count("search/issues", f"author:{USERNAME} is:pr")
    totals["issues"] = search_total_count("search/issues", f"author:{USERNAME} is:issue")

    for item in search_items("search/issues", [f"author:{USERNAME}", "is:pr"], "created", start, end):
        repos.add(repo_name_from_api_url(item["repository_url"]))

    for item in search_items("search/issues", [f"author:{USERNAME}", "is:issue"], "created", start, end):
        repos.add(repo_name_from_api_url(item["repository_url"]))

    for item in search_items("search/commits", [f"author:{USERNAME}"], "author-date", start, end):
        repository = item.get("repository") or {}
        name_with_owner = repository.get("full_name")
        if name_with_owner:
            repos.add(name_with_owner)

    return totals, repos


def display_name(name_with_owner: str, duplicate_repo_names: set[str]) -> str:
    repo_name = name_with_owner.split("/", 1)[1]
    if repo_name.lower() in duplicate_repo_names:
        return name_with_owner
    return repo_name


def render_small_record(stars: int, totals: Counter[str], repos_count: int) -> list[str]:
    rows = [
        ("total stars", stars),
        ("total commits", totals["commits"]),
        ("total prs", totals["prs"]),
        ("total issues", totals["issues"]),
        ("total repos", repos_count),
    ]
    return [f"    {label:<13} {format_number(value):>8}" for label, value in rows]


def render_open_source(traces: dict[str, RepoTrace]) -> list[str]:
    if not traces:
        return ["    no external traces found yet"]

    sorted_traces = sorted(
        traces.values(),
        key=lambda trace: (-trace.prs, -trace.commits, trace.name_with_owner.lower()),
    )
    if MAX_OSS_REPOS > 0:
        sorted_traces = sorted_traces[:MAX_OSS_REPOS]

    repo_name_counts = Counter(trace.name_with_owner.split("/", 1)[1].lower() for trace in sorted_traces)
    duplicate_repo_names = {name for name, count in repo_name_counts.items() if count > 1}
    names = [display_name(trace.name_with_owner, duplicate_repo_names) for trace in sorted_traces]
    width = max(10, *(len(name) for name in names))

    lines = []
    for name, trace in zip(names, sorted_traces):
        prs = f"{trace.prs:,}"
        commits = f"{trace.commits:,}"
        lines.append(f"    {name:<{width}} {prs:>4} PRs   {commits:>5} commits")

    return lines


def render_readme(stars: int, totals: Counter[str], repos_count: int, traces: dict[str, RepoTrace]) -> str:
    small_record = "\n".join(render_small_record(stars, totals, repos_count))
    open_source = "\n".join(render_open_source(traces))

    return f"""<h1 align="center">choi138</h1>
<p align="center"><sub>{TAGLINE}</sub></p>

```txt
    small record

{small_record}


  open source traces

{open_source}
```
"""


def main() -> None:
    user = github_user()
    created_at = parse_github_datetime(user["created_at"])
    excluded_owners = EXCLUDED_OWNERS | github_orgs()

    stars = owned_repo_stars()
    totals, contributed_repos = total_activity(created_at)
    traces = open_source_traces(created_at, excluded_owners)
    contributed_repos.update(traces)

    README.write_text(
        render_readme(stars, totals, len(contributed_repos), traces),
        encoding="utf-8",
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"update_readme.py: {exc}", file=sys.stderr)
        sys.exit(1)
