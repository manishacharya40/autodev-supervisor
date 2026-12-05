"""Prepare an AutoDev checkout from a signed-in GitHub account."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from . import first_run
from .github import IssueReceiptReader
from .routing import ReviewRouter
from .worker import _origin_repository

GIT = ("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")


def _run(argv, message, *, cwd=None, allow_failure=False):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    try:
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(message) from None
    if result.returncode and not allow_failure:
        raise ValueError(message)
    return result


def _ensure_private_repository(repository):
    owner = repository.split("/", 1)[0]
    login = _run(("gh", "api", "user", "--jq", ".login"), "Sign in to GitHub CLI before creating a repository.")
    if login.stdout.strip().casefold() != owner:
        raise ValueError(f"Sign in to GitHub CLI as {owner} to create this private repository.")
    query = ("gh", "repo", "view", repository, "--json", "nameWithOwner,isPrivate")
    message = "AutoDev could not verify access to the requested private GitHub repository."
    info = _run(query, message, allow_failure=True)
    if info.returncode:
        _run(("gh", "repo", "create", repository, "--private", "--add-readme"),
             "GitHub could not create the private repository. Check your GitHub CLI account permissions.")
        info = _run(query, message)
    details = json.loads(info.stdout)
    if details["nameWithOwner"].casefold() != repository or not details["isPrivate"]:
        raise ValueError("Use a private repository with the exact name you entered.")


def desktop_checkout(project: str) -> Path:
    desktop = Path.home() / "Desktop"
    if os.name == "nt":
        result = _run(("powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                       "[Environment]::GetFolderPath('DesktopDirectory')"),
                      "AutoDev could not find your Windows Desktop folder.")
        desktop = Path(result.stdout.strip())
    if not desktop.is_absolute():
        raise ValueError("AutoDev could not find your Desktop folder.")
    return desktop.resolve() / "AutoDev Projects" / project


def checkout_branch(path: Path, repository: str) -> str | None:
    if not (path / ".git").exists():
        return None
    message = "AutoDev could not verify the existing Git checkout."
    origin = _run((*GIT, "config", "--get", "remote.origin.url"), message, cwd=path, allow_failure=True)
    try:
        matches = not origin.returncode and _origin_repository(origin.stdout.strip()) == repository
    except ValueError:
        matches = False
    if not matches:
        return None
    top = _run((*GIT, "rev-parse", "--show-toplevel"), message, cwd=path).stdout.strip()
    if Path(top).resolve() != path:
        return None
    return _run((*GIT, "branch", "--show-current"), message, cwd=path).stdout.strip()


def find_checkout(repository: str, managed: Path, branch: str) -> tuple[Path, str] | None:
    """Look for a uniquely matching checkout in the user's usual project folders."""
    home = Path.home().resolve()
    desktop = managed.parent.parent
    name = repository.rsplit("/", 1)[1]
    roots = (home, desktop, home / "Documents", home / "Downloads", home / "source" / "repos")
    candidates = [managed]
    for root in dict.fromkeys(roots):
        candidates.append(root / name)
        candidates.extend(root.glob(f"*/{name}"))
    resolved = {path.resolve() for path in candidates if (path / ".git").exists()}
    matches = []
    for path in sorted(resolved):
        if not (path.is_relative_to(home) or path.is_relative_to(desktop)):
            continue
        current_branch = checkout_branch(path, repository)
        if current_branch is not None:
            matches.append((path, current_branch))
    if branch and len(matches) > 1:
        matches = [match for match in matches if match[1] == branch] or matches
    if len(matches) > 1:
        raise ValueError("More than one local checkout matches. Choose Existing checkout folder in Advanced settings.")
    return matches[0] if matches else None


def verified_receipt_identity(data: Path) -> tuple[int, int, str]:
    database = data / first_run.STATE / "reviews.sqlite3"
    if database.is_file():
        rows = ReviewRouter(database).status()
        result = next((row for row in rows if row["project_id"] == first_run.PROJECT
                       and row["task_id"] == first_run.TASK and row["verdict"] == "pass"), None)
        if result:
            kind, _, _, author, app = result["receipt_source"].split(":")
            if kind == "github":
                account = _run(("gh", "api", "user"), "Sign in to GitHub CLI before setting up review receipts.")
                identity = json.loads(account.stdout)
                if identity["id"] != int(author):
                    raise ValueError("Use the same GitHub CLI account that passed the installation review.")
                return int(author), int(app), identity["login"]
    raise ValueError("Complete the ChatGPT installation review so AutoDev can set up the review issue.")


def prepare_receipt_issue(repository: str, project: str, identity: tuple[int, int, str]) -> IssueReceiptReader:
    author, app, login = identity
    title = f"AutoDev review receipts for {project}"
    marker = f"<!-- autodev-receipts:{project} -->"
    existing = _run(("gh", "issue", "list", "--repo", repository, "--author", login, "--state", "open",
                     "--limit", "100", "--json", "number,title,body"),
                    "AutoDev could not read the repository's issues. Check GitHub access and enable Issues.")
    for issue in json.loads(existing.stdout):
        if issue["title"] == title and issue["body"].rstrip().endswith(marker):
            return IssueReceiptReader(repository, issue["number"], author, app)
    result = _run(("gh", "api", "--method", "POST", f"repos/{repository}/issues", "--raw-field", f"title={title}",
                   "--raw-field", f"body=This issue records AutoDev review receipts.\n\n{marker}", "--jq", ".number"),
                  "AutoDev could not create a review issue. Check GitHub write access and enable Issues.")
    return IssueReceiptReader(repository, int(result.stdout), author, app)


def prepare_checkout(repository: str, branch: str, destination: Path, *, create_repository: bool) -> None:
    """Clone the selected branch, creating it from the default branch when needed."""
    _run((*GIT, "check-ref-format", "--branch", branch), "Enter a valid development branch name.")
    remote = f"https://github.com/{repository}.git"
    if destination.exists():
        if checkout_branch(destination, repository) != branch:
            raise ValueError("The checkout folder already exists and does not match this repository and branch.")
        if create_repository:
            _ensure_private_repository(repository)
        return
    if create_repository:
        _ensure_private_repository(repository)

    ref = f"refs/heads/{branch}"
    refs = _run((*GIT, "ls-remote", "--heads", "--", remote),
                "AutoDev could not reach this repository. Check GitHub CLI sign-in and repository access.")
    published = {line.partition("\t")[2] for line in refs.stdout.splitlines()}
    if ref not in published and branch.casefold() in {"main", "master"}:
        raise ValueError("Choose a dedicated development branch for AutoDev to create.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".autodev-clone-", dir=destination.parent) as temp:
        clone = Path(temp) / "checkout"
        selection = ("--branch", branch) if ref in published else ()
        _run((*GIT, "clone", "--single-branch", *selection, "--", remote, str(clone)),
             "AutoDev could not download the checkout. Check the repository's default branch and access.")
        if not published:
            seed_branch = _run((*GIT, "symbolic-ref", "--short", "HEAD"),
                               "AutoDev could not identify the initial branch.", cwd=clone).stdout.strip()
            seed_ref = f"refs/heads/{seed_branch}"
            (clone / "README.md").write_text(f"# {repository.split('/', 1)[1]}\n", encoding="utf-8")
            message = "AutoDev could not initialize the empty GitHub repository. Check write access and try again."
            _run((*GIT, "add", "--", "README.md"), message, cwd=clone)
            _run((*GIT, "-c", "user.name=AutoDev setup", "-c", "user.email=autodev@localhost", "-c",
                  "commit.gpgSign=false", "commit", "-m", "Initialize the project"), message, cwd=clone)
            _run((*GIT, "push", f"--force-with-lease={seed_ref}:", "origin", f"HEAD:{seed_ref}"), message, cwd=clone)
            published.add(seed_ref)
        if ref not in published:
            _run((*GIT, "rev-parse", "--verify", "HEAD"),
                 "AutoDev could not find the GitHub repository's default branch.", cwd=clone)
            _run((*GIT, "switch", "-c", branch), "AutoDev could not create the development branch.", cwd=clone)
            # Require an absent remote ref, including when another client creates it concurrently.
            _run((*GIT, "push", f"--force-with-lease={ref}:", "--set-upstream", "origin", f"HEAD:{ref}"),
                 "GitHub could not create the development branch. Check write access and try again.", cwd=clone)
        clone.rename(destination)
