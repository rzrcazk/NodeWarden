"""Git and GitHub operations for NodeWarden upstream sync."""

import json
import os
import subprocess
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def report(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(message + "\n\n")


def request(path, token):
    req = Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
    )
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(req, timeout=60) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"GitHub returned HTTP {error.code} for GET {path}") from None
    except (TimeoutError, URLError) as error:
        detail = error.reason if isinstance(error, URLError) else "timeout"
        raise RuntimeError(f"GitHub connection failed for GET {path}: {detail}") from None


def git(directory, *args, allow_status_one=False, env=None):
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    command = ["git", "-C", directory]
    result = subprocess.run(
        [*command, *args], env=environment, capture_output=True, text=True, errors="replace", timeout=300
    )
    if allow_status_one and result.returncode == 1:
        return None
    if result.returncode:
        # Git HTTP errors can echo user credential configuration. Keep CI output to the operation.
        raise RuntimeError(f"Git {args[0]} failed (exit {result.returncode}).")
    return result.stdout.strip()


def ancestor(directory, older, newer):
    return git(directory, "merge-base", "--is-ancestor", older, newer, allow_status_one=True) is not None
