"""Publish a run's files to GitHub as one commit on its own branch, plus a pull request.

Only the worker uses this, with the token from its environment (GITHUB_TOKEN).
The token goes into the Authorization header of one httpx client and nowhere
else: error messages are built from the status code and GitHub's `message`
field, never from the request or its headers.

Call sequence (REST API, version API_VERSION; R = /repos/{owner}/{repo}):

    GET   R                              default branch (and access check)
    GET   R/git/ref/heads/<branch>       404: fresh publish; 200: a rerun
    GET   R/git/ref/heads/<default>      fresh only: the base commit
    GET   R/git/commits/<base>           its tree
    GET   R/contents/<folder>?ref=<base> files already in the folder (404: none)
    POST  R/git/blobs                    one per file
    POST  R/git/trees                    base_tree + blobs + deletions of stale generated files
    POST  R/git/commits                  skipped when the tree equals the base tree
    POST  R/git/refs | PATCH R/git/refs/heads/<branch>   fresh | rerun
    GET   R/pulls?head=<owner>:<branch>&state=open, then POST R/pulls if none

Safe to repeat. Git trees are content-addressed, so the same files give the
same tree SHA: a rerun whose branch already holds them makes no new commit. A
422 on creating the ref or the PR means it already exists (or a retry already
made it); the state is read again instead of matching GitHub's message text.
"""
from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

from app.terraform.renderer import OUTPUT_FILES

API_URL = "https://api.github.com"
# Newest version (docs, 2026-12-05). Its breaking changes touch none of the fields read here.
API_VERSION = "2026-03-10"

# Same rule as the API's ProjectCreate.github_repo, plus no "." or ".." parts.
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_SLUG = 40
README = "README.md"
_SERVICE_FILE = re.compile(r"^service_[A-Za-z0-9_-]+\.tf$")

REQUEST_TIMEOUT_S = 10.0  # GitHub itself times out requests after 10 s
DEFAULT_BUDGET_S = 60.0  # the whole publish, retries and waits included
DEFAULT_MAX_RETRIES = 3  # per call
MAX_MESSAGE = 300


class PublishError(Exception):
    """A publish that did not happen. `cls` goes into run.error; `message` is shown as is."""

    def __init__(self, cls: str, message: str):
        super().__init__(message)
        self.cls, self.message = cls, message


@dataclass(frozen=True)
class PublishRequest:
    repo: str  # owner/name
    branch: str
    folder: str  # e.g. infra/shop-3; every file goes under it
    files: dict[str, str]  # file name -> content
    title: str
    message: str  # commit message
    body: str  # PR description


@dataclass(frozen=True)
class PullRequest:
    url: str
    number: int
    branch: str


PublishFn = Callable[[PublishRequest], PullRequest]


def branch_name(run_id: str) -> str:
    # 12 hex digits (48 bits): two runs in one repository sharing a branch is
    # what a short id risks; at 8 digits that becomes likely near 65,000 runs.
    return f"infrapilot/run-{run_id.replace('-', '')[:12]}"


def project_folder(project_name: str, project_id: int) -> str:
    """infra/<slug>-<id>: keyed on the project, so every run of a project updates
    one folder (the spec name is model-chosen and can change between runs), and
    the id keeps two projects with the same name apart."""
    ascii_ = unicodedata.normalize("NFKD", project_name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_.lower()).strip("-")[:MAX_SLUG].rstrip("-")
    return f"infra/{slug or 'project'}-{project_id}"


def is_generated_name(name: str) -> bool:
    """A file name InfraPilot writes; only these may be deleted from the folder."""
    return name in OUTPUT_FILES or name == README or bool(_SERVICE_FILE.match(name))


def not_configured(req: PublishRequest) -> PullRequest:
    """The publisher when GITHUB_TOKEN is not set."""
    raise PublishError("github_not_configured", "GitHub token not configured")


def _clean(text: str) -> str:
    text = "".join(ch if unicodedata.category(ch) != "Cc" else " " for ch in text)
    return text[:MAX_MESSAGE]


def _github_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return ""
    msg = data.get("message") if isinstance(data, dict) else None
    return _clean(msg) if isinstance(msg, str) else ""


class GitHubPublisher:
    """Callable as a PublishFn. One publish at a time per instance (the worker
    handles one run at a time); per-publish state lives on the instance."""

    def __init__(
        self,
        token: SecretStr,
        *,
        base_url: str = API_URL,
        budget_s: float = DEFAULT_BUDGET_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,  # for x-ratelimit-reset (epoch seconds)
    ):
        self._token = token
        self.base_url, self.budget_s, self.max_retries = base_url, budget_s, max_retries
        self.sleep, self.clock, self.wall = sleep, clock, wall

    def __repr__(self) -> str:
        return f"GitHubPublisher(base_url={self.base_url!r})"

    # --- HTTP ---------------------------------------------------------------

    def _rate_limit_wait(self, resp: httpx.Response) -> float | None:
        """Seconds to wait if this is a rate limit, else None (GitHub docs: 403 or 429)."""
        if resp.status_code not in (403, 429):
            return None
        h = resp.headers
        if (ra := h.get("retry-after")) is not None:
            try:
                return max(0.0, float(ra))
            except ValueError:
                return 60.0
        if h.get("x-ratelimit-remaining") == "0":
            try:
                return max(0.0, float(h.get("x-ratelimit-reset", "")) - self.wall())
            except ValueError:
                return 60.0
        if "secondary rate limit" in _github_message(resp).lower():
            return 60.0  # docs: wait at least one minute
        return None

    def _call(self, method: str, path: str, what: str, *, allow: tuple[int, ...] = (),
              **kw: Any) -> httpx.Response:
        """One API call with retries for network errors, 5xx and rate limits.
        Returns 2xx and `allow`ed statuses; raises PublishError for the rest."""
        for attempt in range(self.max_retries + 1):
            left = self._deadline - self.clock()
            if left <= 0:
                raise PublishError("github_unavailable", f"GitHub did not respond in time ({what})")
            try:
                resp = self._client.request(method, path, timeout=min(REQUEST_TIMEOUT_S, left), **kw)
            except httpx.TransportError as exc:  # connect, read, timeouts
                cls, why, wait = "github_unavailable", f"network error: {type(exc).__name__}", 2.0 ** attempt
            else:
                if resp.is_success or resp.status_code in allow:
                    return resp
                if (rl := self._rate_limit_wait(resp)) is not None:
                    cls, why, wait = "github_rate_limited", "GitHub rate limit reached", rl
                elif resp.status_code >= 500:
                    cls, why, wait = "github_unavailable", f"GitHub error {resp.status_code}", 2.0 ** attempt
                else:
                    raise self._permanent(resp, what)
            if attempt == self.max_retries or self.clock() + wait > self._deadline:
                raise PublishError(cls, f"{why} ({what}); try approving again later")
            self.sleep(wait)
        raise AssertionError("unreachable")

    def _permanent(self, resp: httpx.Response, what: str) -> PublishError:
        code, msg = resp.status_code, _github_message(resp)
        if code == 401:
            return PublishError("github_auth", "GitHub rejected the token (401): check GITHUB_TOKEN")
        if code == 403:
            return PublishError("github_permission",
                                f"The token may not {what} in {self._repo} (403): it needs Contents and "
                                "Pull requests read/write on this repository")
        return PublishError("github_error", f"GitHub refused to {what} ({code}): {msg or 'no message'}")

    @staticmethod
    def _json(resp: httpx.Response, *keys: str) -> Any:
        try:
            value: Any = resp.json()
            for k in keys:
                value = value[k]
            return value
        except (ValueError, KeyError, TypeError, IndexError):
            raise PublishError("github_error", "GitHub sent an unexpected response") from None

    # --- steps ---------------------------------------------------------------

    def _ref(self, branch: str) -> str | None:
        resp = self._call("GET", f"{self._r}/git/ref/heads/{branch}", "read a branch", allow=(404,))
        return None if resp.status_code == 404 else self._json(resp, "object", "sha")

    def _existing_files(self, folder: str, ref: str) -> set[str]:
        resp = self._call("GET", f"{self._r}/contents/{folder}", "read the folder",
                          params={"ref": ref}, allow=(404,))
        if resp.status_code == 404:
            return set()
        entries = self._json(resp)
        if not isinstance(entries, list):
            raise PublishError("github_error", f"{folder} exists in the repository and is not a folder")
        return {e["name"] for e in entries if isinstance(e, dict) and e.get("type") == "file"}

    def _tree(self, req: PublishRequest, base_commit: str, base_tree: str) -> str:
        entries: list[dict[str, Any]] = []
        for name, content in sorted(req.files.items()):
            resp = self._call("POST", f"{self._r}/git/blobs", "create a file",
                              json={"content": content, "encoding": "utf-8"})
            entries.append({"path": f"{req.folder}/{name}", "mode": "100644", "type": "blob",
                            "sha": self._json(resp, "sha")})
        # A generated file this run no longer produces (e.g. a removed service) would
        # keep its resources alive; anything else in the folder is the user's.
        stale = {n for n in self._existing_files(req.folder, base_commit)
                 if is_generated_name(n) and n not in req.files}
        entries += [{"path": f"{req.folder}/{n}", "mode": "100644", "type": "blob", "sha": None}
                    for n in sorted(stale)]
        resp = self._call("POST", f"{self._r}/git/trees", "create the file tree",
                          json={"base_tree": base_tree, "tree": entries})
        return self._json(resp, "sha")

    def _commit_to_branch(self, req: PublishRequest, default: str) -> None:
        """Make the branch hold these files, with one InfraPilot commit on top of it."""
        # Two passes at most. A second pass happens only when the branch appeared
        # (422 on creating it) or moved (422 on a non-fast-forward update) between
        # our read and our write; it re-reads the head and rebuilds tree and commit.
        for _ in range(2):
            head = self._ref(req.branch)
            # A rerun builds on the BRANCH head, not the default branch: the branch
            # may hold commits someone else pushed to it (a fix outside the folder,
            # an edit to a generated file). Starting again from the default branch
            # would need a force push and silently drop their work. Building on the
            # head keeps their files, replaces only the files this run writes (and
            # removes stale generated ones), and is a fast-forward GitHub accepts
            # with force: false.
            base = head if head is not None else self._ref(default)
            if base is None:
                raise PublishError("github_error", f"the default branch {default} has no commits")
            base_tree = self._json(self._call("GET", f"{self._r}/git/commits/{base}", "read a commit"),
                                   "tree", "sha")
            tree = self._tree(req, base, base_tree)
            if tree == base_tree:
                if head is not None:
                    return  # a rerun: the branch already holds these files
                raise PublishError("no_changes", f"{req.folder} in {self._repo} already has exactly "
                                   "these files; there is nothing to propose")
            commit = self._json(self._call("POST", f"{self._r}/git/commits", "create a commit",
                                           json={"message": req.message, "tree": tree, "parents": [base]}),
                                "sha")
            if head is not None:
                resp = self._call("PATCH", f"{self._r}/git/refs/heads/{req.branch}", "update the branch",
                                  json={"sha": commit, "force": False}, allow=(422,))
            else:
                resp = self._call("POST", f"{self._r}/git/refs", "create the branch",
                                  json={"ref": f"refs/heads/{req.branch}", "sha": commit}, allow=(422,))
            if resp.status_code != 422:
                return
            # 422: the branch was created or moved meanwhile. Our commit is left
            # unreferenced (harmless); read the branch again and rebuild once.
        raise PublishError("branch_changed", "the branch changed while publishing; approve again")

    def _find_pr(self, owner: str, branch: str) -> PullRequest | None:
        resp = self._call("GET", f"{self._r}/pulls", "list pull requests",
                          params={"head": f"{owner}:{branch}", "state": "open"})
        prs = self._json(resp)
        if not isinstance(prs, list) or not prs:
            return None
        return PullRequest(url=self._json(resp, 0, "html_url"), number=self._json(resp, 0, "number"),
                           branch=branch)

    def __call__(self, req: PublishRequest) -> PullRequest:
        if not REPO_RE.match(req.repo) or any(p in (".", "..") for p in req.repo.split("/")):
            raise PublishError("invalid_repo", f"{req.repo!r} is not a GitHub repository name (owner/name)")
        owner, name = req.repo.split("/")
        self._repo, self._r = req.repo, f"/repos/{owner}/{name}"
        self._deadline = self.clock() + self.budget_s
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}",
                   "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                   "User-Agent": "InfraPilot"}
        with httpx.Client(base_url=self.base_url, headers=headers, follow_redirects=False) as client:
            self._client = client
            resp = self._call("GET", self._r, "read the repository", allow=(404,))
            if resp.status_code == 404:
                raise PublishError("repo_not_found", f"Repository {req.repo} was not found, or the token "
                                   "cannot see it")
            default = self._json(resp, "default_branch")
            self._commit_to_branch(req, default)
            if (pr := self._find_pr(owner, req.branch)) is not None:
                return pr
            resp = self._call("POST", f"{self._r}/pulls", "open the pull request", allow=(422,),
                              json={"title": req.title, "head": req.branch, "base": default,
                                    "body": req.body})
            if resp.status_code == 422:  # usually: it exists already (an earlier try made it)
                if (pr := self._find_pr(owner, req.branch)) is not None:
                    return pr
                raise PublishError("github_error", "GitHub refused to open the pull request (422): "
                                   f"{_github_message(resp) or 'no message'}")
            return PullRequest(url=self._json(resp, "html_url"), number=self._json(resp, "number"),
                               branch=req.branch)
