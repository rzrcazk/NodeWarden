"""Sync NodeWarden from its upstream branch and observe Cloudflare Workers Builds."""

import hashlib
import os
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlencode

from github_util import ancestor, git, report, request
from sync_review import review_reasons as branch_review_reasons

UPSTREAM = "shuaiplus/nodewarden"
FORK = "rzrcazk/NodeWarden"
UPSTREAM_REF = FORK_REF = "refs/heads/main"
WORKER = "nodewarden"
MAX_FILES = 40
MAX_LINES = 1200
GITHUB_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
SSH_FORK = f"ssh://git@ssh.github.com:443/{FORK}.git"


def fetch_refs(directory):
    git(directory, "init", "--bare", "--quiet")
    git(directory, "fetch", "--quiet", "--no-tags", f"https://github.com/{UPSTREAM}.git",
        f"{UPSTREAM_REF}:refs/heads/source")
    git(directory, "fetch", "--quiet", "--no-tags", f"https://github.com/{FORK}.git",
        f"{FORK_REF}:refs/heads/current")
    current = git(directory, "rev-parse", "refs/heads/current")
    source = git(directory, "rev-parse", "refs/heads/source")
    return current, source


def check_schedule(directory, tree):
    # Inspect the candidate tree as data. Never execute upstream code with the deploy key.
    for path in ("wrangler.toml", "wrangler.kv.toml"):
        cfg = tomllib.loads(git(directory, "show", f"{tree}:{path}"))
        if (cfg.get("name") != WORKER or cfg.get("main") != "src/index.ts" or
                cfg.get("triggers", {}).get("crons") != ["0 * * * *"]):
            raise RuntimeError(f"Review {path}: expected the hourly NodeWarden scheduler.")
    source = git(directory, "show", f"{tree}:src/index.ts")
    # Pin only the scheduled handler signature and gate, not the backup implementation.
    marker = "  async scheduled("
    start = source.find(marker)
    closing = "\n    }"
    end = source.find(closing, start)
    if (source.count(marker) != 1 or end < 0 or
            hashlib.sha256(source[start:end + len(closing)].encode()).hexdigest() !=
            "36043a7c76335b1a4780a16656a4098ade869907218380e60e165b630a1c8780"):
        raise RuntimeError("Review the 4–8 hour schedule before syncing NodeWarden.")


def review_reasons(directory, current, source):
    return branch_review_reasons(directory, current, source, max_files=MAX_FILES, max_lines=MAX_LINES)


def ssh_environment(directory, private_key):
    key = Path(directory) / "deploy-key"
    key.touch(mode=0o600)
    key.write_text(private_key.rstrip() + "\n")
    known_hosts = Path(directory) / "known_hosts"
    known_hosts.write_text(f"[ssh.github.com]:443 {GITHUB_KEY}\n")
    return {
        "GIT_SSH_COMMAND": shlex.join([
            "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "ConnectTimeout=15", "-i", str(key),
        ])
    }


def merge_tree(directory, current, source):
    result = git(directory, "merge-tree", "--write-tree", current, source, allow_status_one=True)
    return result.splitlines()[0] if result else None


def update_branch(directory, current, source, tree, ssh):
    latest = git(directory, "ls-remote", "--exit-code", f"https://github.com/{UPSTREAM}.git",
                 UPSTREAM_REF).split()[0]
    if latest != source:
        raise RuntimeError("Upstream moved during review. Run the check again for its new commit.")
    revision = git(directory, "-c", "user.name=github-actions[bot]",
                   "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                   "commit-tree", tree, "-p", current, "-p", source,
                   "-m", f"Merge NodeWarden upstream {source}")
    git(directory, "push", SSH_FORK, f"{revision}:{FORK_REF}", env=ssh)
    report(f"Updated [NodeWarden main](https://github.com/{FORK}/commit/{revision}) to `{revision}`.")
    return revision


def verify_build(revision, token, *, wait, skip_requested=False):
    query = urlencode({"check_name": f"Workers Builds: {WORKER}", "filter": "latest"})
    path = f"/repos/{FORK}/commits/{revision}/check-runs?{query}"
    deadline = time.monotonic() + 15 * 60
    while True:
        checks = request(path, token)["check_runs"]
        builds = [check for check in checks if check["app"]["slug"] == "cloudflare-workers-and-pages"]
        if builds:
            build = builds[0]
            url = build["details_url"]
            if build["status"] == "completed":
                if not wait and skip_requested and build["conclusion"] == "skipped":
                    report("Build intentionally skipped for this commit. No deployment verified.")
                    return
                if build["conclusion"] != "success":
                    raise RuntimeError(f"Cloudflare Workers Builds reported {build['conclusion']}: {url}")
                report(f"[Cloudflare Workers Builds verified `{revision[:8]}`]({url})")
                return
        if not wait:
            report("Cloudflare has no completed build for the current fork commit.")
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Cloudflare deployment has not been verified. Check Workers Builds for the synced commit.")
        time.sleep(20)


def run():
    mode = os.environ.get("NODEWARDEN_RUN_MODE", "check")
    enable_sync = os.environ.get("NODEWARDEN_SYNC_ENABLED") == "true"
    private_key = os.environ.get("NODEWARDEN_DEPLOY_KEY")
    token = os.environ.get("GH_TOKEN")
    if mode == "sync" and not enable_sync:
        raise RuntimeError("Enable NODEWARDEN_SYNC_ENABLED to run a manual sync.")
    execute = mode in {"scheduled", "sync"} and enable_sync
    if execute and not private_key:
        raise RuntimeError("Missing the NodeWarden repository deploy key.")
    with tempfile.TemporaryDirectory(prefix="nodewarden-sync-") as directory:
        current, source = fetch_refs(directory)
        workflow_revision = os.environ.get("GITHUB_SHA")
        if execute and workflow_revision and current != workflow_revision:
            raise RuntimeError("NodeWarden main moved after the workflow started. Start a fresh run.")
        ssh = ssh_environment(directory, private_key) if private_key else None
        if ssh and mode == "check":
            git(directory, "push", "--dry-run", SSH_FORK, f"{current}:{FORK_REF}", env=ssh)
            report("The NodeWarden deploy key passed the Git push dry run.")
        report(f"NodeWarden fork `{current[:8]}`, upstream `{source[:8]}`.")
        check_schedule(directory, current)
        if ancestor(directory, source, current):
            report("The production branch already contains the upstream commit.")
            subject = git(directory, "log", "-1", "--format=%s", current)
            verify_build(current, token, wait=False, skip_requested=subject.startswith("[skip ci]"))
            return
        tree = merge_tree(directory, current, source)
        if tree:
            check_schedule(directory, tree)
        reasons = review_reasons(directory, current, tree) if tree else ["The merge has conflicts."]
        if reasons:
            report(f"[NodeWarden changes need review](https://github.com/{FORK}/compare/{current}...{source}).")
            for reason in reasons:
                report(f"- {reason}")
            print("::error title=上游同步已暂停::合并冲突或敏感变更，请查看运行摘要中的差异和原因。")
            raise RuntimeError("Upstream changes require manual review. Production was not updated.")
        if not execute:
            report("The change meets the sync rules. Check mode does not push.")
            return
        revision = update_branch(directory, current, source, tree, ssh)
        verify_build(revision, token, wait=True)


if __name__ == "__main__":
    try:
        run()
    except (RuntimeError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
        report(f"NodeWarden sync stopped: {error}")
        sys.exit(1)
