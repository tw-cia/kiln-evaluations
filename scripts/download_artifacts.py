#!/usr/bin/env python3
"""Download the artifacts of the evaluate workflow's runs, ready to analyse.

    scripts/download_artifacts.py                      # the 20 latest runs, into ./artifacts
    scripts/download_artifacts.py --limit 100 --dir /tmp/all
    scripts/download_artifacts.py --run 46689742727    # one run
    scripts/download_artifacts.py --only 'session-*' --only 'live-resources-*'
    scripts/download_artifacts.py --conclusion failure --model claude-haiku-5-5

Layout (one directory per run, one per artifact, plus the run's own facts):

    artifacts/<run_id>/run.json                     title, sha, conclusion, URL, timings, and every attempt's jobs
    artifacts/<run_id>/<artifact-name>/...          session-<case>-<model>, live-resources-..., workspace-...

Needs the GitHub CLI (`gh`), logged in. Runs are skipped when already downloaded, so it is safe to re-run.
An artifact name exists once per run: a re-run that uploads the same name replaces the earlier attempt's file, so
artifacts are the latest attempt's; only job results (run.json) are kept for every attempt.
Artifacts expire (workspace-* after a day, session-* and live-resources-* after 30): expired ones are listed, not fetched.
"""

import argparse
import fnmatch
import json
import subprocess
import sys
from pathlib import Path

WORKFLOW = "evaluate.yml"


def gh(*args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"gh {' '.join(args)}\n{result.stderr.strip()}")
    return result.stdout


def api(path, **fields):
    args = ["api", "--method", "GET", "--paginate", "--slurp", path]  # fields would make it a POST otherwise
    for key, value in fields.items():
        args += ["-F", f"{key}={value}"]
    pages = json.loads(gh(*args))
    return pages if isinstance(pages, list) else [pages]


def current_repo():
    return json.loads(gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]


def list_runs(repo, limit, conclusion):
    fields = "databaseId,displayTitle,headSha,headBranch,event,status,conclusion,createdAt,updatedAt,url,attempt"
    args = ["run", "list", "--repo", repo, "--workflow", WORKFLOW, "--limit", str(limit), "--json", fields]
    if conclusion:
        args += ["--status", conclusion]
    return json.loads(gh(*args))


def run_artifacts(repo, run_id):
    artifacts = []
    for page in api(f"repos/{repo}/actions/runs/{run_id}/artifacts", per_page=100):
        artifacts += page.get("artifacts", [])
    return artifacts


def summarise_jobs(jobs):
    return [
        {
            "name": job["name"],
            "conclusion": job["conclusion"],
            "started_at": job["started_at"],
            "completed_at": job["completed_at"],
            "failed_steps": [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"],
        }
        for job in jobs
    ]


def run_attempts(repo, run_id, attempts):
    """Every attempt's jobs, not just the latest: a re-run shows what failed the first time."""
    history = []
    for number in range(1, attempts + 1):
        jobs = []
        for page in api(f"repos/{repo}/actions/runs/{run_id}/attempts/{number}/jobs", per_page=100):
            jobs += page.get("jobs", [])
        history.append({"attempt": number, "jobs": summarise_jobs(jobs)})
    return history


def wanted(name, patterns, model):
    if patterns and not any(fnmatch.fnmatch(name, p) for p in patterns):
        return False
    return not model or name.endswith(f"-{model}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help="owner/name (default: the repository of the current directory)")
    parser.add_argument("--dir", default="artifacts", type=Path, help="where to put everything (default: artifacts)")
    parser.add_argument("--limit", type=int, default=20, help="how many of the latest runs to look at (default: 20)")
    parser.add_argument("--run", type=int, action="append", help="a specific run id (repeatable); ignores --limit")
    parser.add_argument("--only", action="append", help="download only artifacts matching this glob (repeatable)")
    parser.add_argument("--model", help="only artifacts of this model, e.g. claude-haiku-5-5")
    parser.add_argument("--conclusion", help="only runs with this status/conclusion, e.g. failure or success")
    parser.add_argument("--force", action="store_true", help="download again even if already present")
    args = parser.parse_args()

    repo = args.repo or current_repo()
    if args.run:
        runs = [json.loads(gh("run", "view", str(r), "--repo", repo, "--json",
                              "databaseId,displayTitle,headSha,headBranch,event,status,conclusion,createdAt,updatedAt,url,attempt"))
                for r in args.run]
    else:
        runs = list_runs(repo, args.limit, args.conclusion)

    args.dir.mkdir(parents=True, exist_ok=True)
    fetched = skipped = expired = 0
    for run in runs:
        run_id = run["databaseId"]
        run_dir = args.dir / str(run_id)
        run_dir.mkdir(exist_ok=True)
        run["attempts"] = run_attempts(repo, run_id, run.get("attempt") or 1)
        (run_dir / "run.json").write_text(json.dumps(run, indent=2))

        for artifact in run_artifacts(repo, run_id):
            name = artifact["name"]
            if not wanted(name, args.only, args.model):
                continue
            if artifact.get("expired"):
                expired += 1
                print(f"{run_id}  {name}: expired")
                continue
            target = run_dir / name
            if target.exists() and any(target.iterdir()) and not args.force:
                skipped += 1
                continue
            # the artifact's name comes from our own workflow, but never let it escape the run directory
            if "/" in name or name.startswith("."):
                print(f"{run_id}  {name}: unsafe name, skipped")
                continue
            print(f"{run_id}  {name}")
            gh("run", "download", str(run_id), "--repo", repo, "--name", name, "--dir", str(target))
            fetched += 1

    print(f"\n{len(runs)} run(s): {fetched} artifact(s) downloaded, {skipped} already present, {expired} expired -> {args.dir}")


if __name__ == "__main__":
    main()
