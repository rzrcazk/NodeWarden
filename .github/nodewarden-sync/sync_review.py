"""Find changes that require review before updating a production branch."""

import json
import re
from pathlib import PurePosixPath

from github_util import git

LOCKFILES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock"}
ENV_USAGE = re.compile(
    r"""\benv\s*(?:\??\.\s*[A-Z][A-Z0-9_]*|(?:\?\.)?\s*\[['"][A-Z][A-Z0-9_]*['"]\])"""
    r"""|\b(?:vars|secrets)\.[A-Z][A-Z0-9_]*|\${?\b[A-Z][A-Z0-9_]+\b"""
    r"""|^\s*[A-Z][A-Z0-9_]+\??:\s*[^:]"""
)


def deployment_path(path):
    parts = path.parts
    return (
        path.name.startswith(("wrangler.", ".env.", ".dev.vars."))
        or path.name in {".env", ".dev.vars", ".envrc", "cloudflare.config.ts"}
        or any(part in {"migrations", "d1-migrations"} for part in parts[:-1])
        or parts[:2] == (".github", "workflows")
        or parts[:2] == (".github", "nodewarden-sync")
    )


def review_reasons(directory, current, source, *, max_files, max_lines):
    numbers = git(directory, "diff", "--no-ext-diff", "--no-renames", "--numstat", "-z",
                  current, source)
    rows = [row.split("\t", 2) for row in numbers.split("\0") if row]
    paths = [PurePosixPath(row[2]) for row in rows]
    protected = [path.as_posix() for path in paths if deployment_path(path)]
    reasons = []
    if protected:
        reasons.append("Deployment or migration files changed: " + json.dumps(protected[:10]))

    lines = sum(
        int(added) + int(removed)
        for (added, removed, _), path in zip(rows, paths)
        if added != "-" and path.name not in LOCKFILES
    )
    if len(paths) > max_files or lines > max_lines:
        reasons.append(f"Large change: {len(paths)} paths and {lines} changed lines excluding lockfiles.")
    if reasons or not paths:
        return reasons

    patch = git(directory, "diff", "--no-ext-diff", "--no-textconv", "--unified=0",
                current, source, "--", *(f":(exclude,glob)**/{name}" for name in sorted(LOCKFILES)))
    inside_hunk = False
    changes = {"+": set(), "-": set()}
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            inside_hunk = False
        elif line.startswith("@@ "):
            inside_hunk = True
        elif inside_hunk and line[:1] in changes and ENV_USAGE.search(line[1:]):
            changes[line[0]].add(line[1:].strip())
    if changes["+"] != changes["-"]:
        reasons.append("Code referencing environment variables or runtime bindings changed.")
    return reasons
