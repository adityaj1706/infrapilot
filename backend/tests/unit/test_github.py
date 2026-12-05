"""The GitHub publisher against a stateful fake GitHub served through respx.

The fake keeps refs, content-addressed trees, commits and pull requests, so a
crash-and-rerun test checks real state (one commit, one PR) instead of a
scripted reply sequence. It follows the documented API: 404 for a missing ref
or path, 422 for an existing ref, a delete of a missing tree path, or a PR
that already exists, and fast-forward-only ref updates.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.integrations.github import (
    API_VERSION,
    GitHubPublisher,
    PublishError,
    PublishRequest,
    branch_name,
    is_generated_name,
    not_configured,
    project_folder,
)

TOKEN = "github_pat_TEST_TOKEN_must_never_appear"  # noqa: S105 - a fake, for the leak test
OWNER, NAME = "acme", "infra"
R = f"/repos/{OWNER}/{NAME}"
BRANCH = branch_name("3f2a9c1e-0000-4000-8000-000000000000")
FOLDER = "infra/shop-3"
FILES = {"versions.tf": "terraform {}\n", "network.tf": "# net\n", "README.md": "# Shop\n"}


class Crash(Exception):
    """Raised from inside a request to simulate the worker dying mid-publish."""


class FakeGitHub:
    def __init__(self, default: str = "trunk", repo_files: dict[str, str] | None = None):
        self.default = default
        self.trees: dict[str, dict[str, str]] = {}
        root = self._tree_sha({p: self._blob(c) for p, c in (repo_files or {"README.md": "repo"}).items()})
        self.commits: dict[str, dict] = {"C0": {"tree": root, "parents": [], "message": "init"}}
        self.refs = {f"heads/{default}": "C0"}
        self.prs: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.inject: dict[tuple[str, str], list] = {}  # (method, path suffix) -> responses/exceptions
        self.repo_status = 200
        self.before = None  # optional hook(method, path, body) run before the normal handling

    @staticmethod
    def _blob(content: str) -> str:
        return "b" + hashlib.sha256(content.encode()).hexdigest()[:10]

    def _tree_sha(self, files: dict[str, str]) -> str:
        sha = "t" + hashlib.sha256(json.dumps(sorted(files.items())).encode()).hexdigest()[:10]
        self.trees[sha] = dict(files)
        return sha

    def push(self, changes: dict[str, str], branch: str = BRANCH) -> str:
        """Someone else commits `changes` (path -> content) on top of the branch."""
        head = self.refs[f"heads/{branch}"]
        files = {**self.trees[self.commits[head]["tree"]], **{p: self._blob(c) for p, c in changes.items()}}
        sha = f"C{len(self.commits)}"
        self.commits[sha] = {"tree": self._tree_sha(files), "parents": [head], "message": "someone else"}
        self.refs[f"heads/{branch}"] = sha
        return sha

    def commit_count(self) -> int:
        return len(self.commits) - 1

    def branch_files(self, branch: str = BRANCH) -> dict[str, str]:
        return self.trees[self.commits[self.refs[f"heads/{branch}"]]["tree"]]

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["x-github-api-version"] == API_VERSION
        method, path = request.method, request.url.path
        self.calls.append((method, path.removeprefix(R) or "/"))
        for (m, suffix), queue in self.inject.items():
            if m == method and path.endswith(suffix) and queue:
                item = queue.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
        body = json.loads(request.content) if request.content else {}
        if self.before is not None:
            self.before(method, path, body)
        sub = path.removeprefix(R)
        if sub == "":
            if self.repo_status != 200:
                return httpx.Response(self.repo_status, json={"message": "Not Found"})
            return httpx.Response(200, json={"default_branch": self.default})
        if method == "GET" and sub.startswith("/git/ref/"):
            ref = sub.removeprefix("/git/ref/")
            if ref not in self.refs:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"ref": f"refs/{ref}", "object": {"sha": self.refs[ref]}})
        if method == "GET" and sub.startswith("/git/commits/"):
            c = self.commits[sub.removeprefix("/git/commits/")]
            return httpx.Response(200, json={"sha": sub.rsplit("/", 1)[1], "tree": {"sha": c["tree"]}})
        if method == "GET" and sub.startswith("/contents/"):
            folder = sub.removeprefix("/contents/")
            files = self.trees[self.commits[request.url.params["ref"]]["tree"]]
            names = sorted({p.removeprefix(folder + "/").split("/")[0]: p for p in files
                            if p.startswith(folder + "/")}.items())
            if not names:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=[
                {"name": n, "path": f"{folder}/{n}", "type": "file" if p == f"{folder}/{n}" else "dir"}
                for n, p in names])
        if method == "POST" and sub == "/git/blobs":
            return httpx.Response(201, json={"sha": self._blob(body["content"])})
        if method == "POST" and sub == "/git/trees":
            files = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    if e["path"] not in files:
                        return httpx.Response(422, json={"message": "path does not exist"})
                    del files[e["path"]]
                else:
                    files[e["path"]] = e["sha"]
            return httpx.Response(201, json={"sha": self._tree_sha(files)})
        if method == "POST" and sub == "/git/commits":
            sha = f"C{len(self.commits)}"
            self.commits[sha] = {"tree": body["tree"], "parents": body["parents"], "message": body["message"]}
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and sub == "/git/refs":
            ref = body["ref"].removeprefix("refs/")
            if ref in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[ref] = body["sha"]
            return httpx.Response(201, json={"ref": body["ref"]})
        if method == "PATCH" and sub.startswith("/git/refs/"):
            ref = sub.removeprefix("/git/refs/")
            if self.refs[ref] not in self.commits[body["sha"]]["parents"] and not body.get("force"):
                return httpx.Response(422, json={"message": "Update is not a fast forward"})
            self.refs[ref] = body["sha"]
            return httpx.Response(200, json={})
        if method == "GET" and sub == "/pulls":
            head, state = request.url.params["head"], request.url.params["state"]
            return httpx.Response(200, json=[p for p in self.prs if f"{OWNER}:{p['head']}" == head
                                             and p["state"] == state])
        if method == "POST" and sub == "/pulls":
            if any(p["head"] == body["head"] and p["state"] == "open" for p in self.prs):
                return httpx.Response(422, json={"message": "Validation Failed", "errors": [
                    {"message": f"A pull request already exists for {OWNER}:{body['head']}."}]})
            n = 10 + len(self.prs)
            self.prs.append({"number": n, "head": body["head"], "base": body["base"], "state": "open",
                             "title": body["title"], "body": body["body"],
                             "html_url": f"https://github.com/{OWNER}/{NAME}/pull/{n}"})
            return httpx.Response(201, json=self.prs[-1])
        raise AssertionError(f"unexpected call {method} {path}")


class FakeTime:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


@pytest.fixture
def gh():
    fake = FakeGitHub()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        mock.route(host="api.github.com").mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def clock():
    return FakeTime()


def publisher(clock: FakeTime, **kw) -> GitHubPublisher:
    return GitHubPublisher(SecretStr(TOKEN), sleep=clock.sleep, clock=lambda: clock.now,
                           wall=lambda: clock.now, **kw)


def request(files: dict[str, str] = FILES, repo: str = f"{OWNER}/{NAME}") -> PublishRequest:
    return PublishRequest(repo=repo, branch=BRANCH, folder=FOLDER, files=files,
                          title="InfraPilot: infra/shop-3 (run 3f2a9c1e)", message="InfraPilot run",
                          body="body")


def error_of(fn) -> PublishError:
    with pytest.raises(PublishError) as exc:
        fn()
    return exc.value


# --- success and the exact call sequence ------------------------------------------------


def test_success_makes_each_call_in_order(gh, clock):
    pr = publisher(clock)(request())
    assert (pr.number, pr.branch) == (10, BRANCH)
    assert pr.url == f"https://github.com/{OWNER}/{NAME}/pull/10"
    assert gh.calls == [
        ("GET", "/"),
        ("GET", f"/git/ref/heads/{BRANCH}"),
        ("GET", "/git/ref/heads/trunk"),  # the default branch was looked up, not assumed
        ("GET", "/git/commits/C0"),
        ("POST", "/git/blobs"), ("POST", "/git/blobs"), ("POST", "/git/blobs"),
        ("GET", f"/contents/{FOLDER}"),
        ("POST", "/git/trees"),
        ("POST", "/git/commits"),
        ("POST", "/git/refs"),
        ("GET", "/pulls"),
        ("POST", "/pulls"),
    ]
    # One commit, on top of the default branch, with every file under the folder.
    assert gh.commit_count() == 1
    head = gh.commits[gh.refs[f"heads/{BRANCH}"]]
    assert head["parents"] == ["C0"] and head["message"] == "InfraPilot run"
    files = gh.branch_files()
    assert set(files) == {"README.md", *(f"{FOLDER}/{n}" for n in FILES)}
    assert files["README.md"] == gh._blob("repo")  # the repository's own README is untouched
    assert gh.prs[0]["base"] == "trunk" and gh.prs[0]["body"] == "body"


# --- permanent errors: no retry, a clear message -----------------------------------------


def test_401_is_permanent(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(401, json={"message": "Bad credentials"})]
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "github_auth" and "GITHUB_TOKEN" in err.message
    assert len(gh.calls) == 1 and clock.sleeps == []


def test_403_without_rate_limit_is_a_permission_problem(gh, clock):
    gh.inject[("POST", "/git/blobs")] = [
        httpx.Response(403, json={"message": "Resource not accessible by personal access token"})]
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "github_permission" and "Contents and Pull requests" in err.message
    assert clock.sleeps == []


def test_404_repository(gh, clock):
    gh.repo_status = 404
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "repo_not_found" and f"{OWNER}/{NAME}" in err.message
    assert gh.calls == [("GET", "/")]


@pytest.mark.parametrize("repo", ["acme", "acme/infra/x", "acme/../x", "../infra", "acme/..", "a b/c",
                                  "acme/infra?x=1", ""])
def test_invalid_repo_name_makes_no_request(gh, clock, repo):
    err = error_of(lambda: publisher(clock)(request(repo=repo)))
    assert err.cls == "invalid_repo" and gh.calls == []


def test_other_422_shows_githubs_message(gh, clock):
    gh.inject[("POST", "/git/trees")] = [
        httpx.Response(422, json={"message": "tree.path contains a malformed path"})]
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "github_error" and "malformed path" in err.message


def test_unexpected_response_body_is_a_publish_error_not_a_crash(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(200, json={"name": "infra"})]  # no default_branch
    assert error_of(lambda: publisher(clock)(request())).cls == "github_error"


def test_identical_files_on_a_fresh_branch_is_no_changes(clock):
    # The default branch already holds exactly these files (e.g. an earlier PR was merged).
    fake = FakeGitHub(repo_files={f"{FOLDER}/{n}": c for n, c in FILES.items()})
    with respx.mock() as mock:
        mock.route(host="api.github.com").mock(side_effect=fake.handle)
        err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "no_changes"
    assert ("POST", "/git/commits") not in fake.calls and fake.prs == []


# --- reuse and reruns ---------------------------------------------------------------------


def test_422_on_creating_the_branch_rereads_it_and_reuses_it(gh, clock):
    # Another try created the branch, with these files, between our GET and our POST.
    def racing(method, path, body):
        if method == "POST" and path.endswith("/git/refs") and f"heads/{BRANCH}" not in gh.refs:
            gh.refs[f"heads/{BRANCH}"] = body["sha"]  # the "other" try wins

    gh.before = racing
    pr = publisher(clock)(request())
    assert pr.number == 10
    # The second pass found the branch holding these files: no further commit, no PATCH.
    assert gh.commit_count() == 1
    assert [c for c in gh.calls if c[0] in ("POST", "PATCH") and "refs" in c[1]] == [("POST", "/git/refs")]


def test_existing_open_pr_is_reused(gh, clock):
    gh.prs.append({"number": 4, "head": BRANCH, "base": "trunk", "state": "open", "title": "t", "body": "b",
                   "html_url": f"https://github.com/{OWNER}/{NAME}/pull/4"})
    pr = publisher(clock)(request())
    assert pr.number == 4 and len(gh.prs) == 1
    assert ("POST", "/pulls") not in gh.calls


def test_422_on_creating_the_pr_finds_the_existing_one(gh, clock):
    # The PR was created by a retried POST whose first response was lost.
    pr_json = {"number": 9, "head": BRANCH, "base": "trunk", "state": "open", "title": "t", "body": "b",
               "html_url": f"https://github.com/{OWNER}/{NAME}/pull/9"}
    def lost_response(method, path, body):
        if method == "POST" and path.endswith("/pulls") and not gh.prs:
            gh.prs.append(pr_json)

    gh.before = lost_response
    pr = publisher(clock)(request())
    assert pr.number == 9 and len(gh.prs) == 1
    assert gh.calls[-3:] == [("GET", "/pulls"), ("POST", "/pulls"), ("GET", "/pulls")]


@pytest.mark.parametrize("crash_at", [("POST", "/git/refs"), ("GET", "/pulls"), ("POST", "/pulls")])
def test_rerun_after_a_crash_makes_no_duplicate_commit_or_pr(gh, clock, crash_at):
    """The worker dies at some point; recovery runs PUBLISHING again."""
    # ("POST", "/git/refs"): dies after the commit exists, before the branch points at it.
    gh.inject[crash_at] = [Crash()]
    with pytest.raises(Crash):
        publisher(clock)(request())
    commits_before = gh.commit_count()

    pr = publisher(clock)(request())  # the rerun
    pr_again = publisher(clock)(request())  # and once more, as if it crashed after the PR too

    assert pr == pr_again and len(gh.prs) == 1
    assert set(gh.branch_files()) == {"README.md", *(f"{FOLDER}/{n}" for n in FILES)}
    if crash_at == ("POST", "/git/refs"):
        # The first commit was never referenced (an orphan, harmless); the rerun made the one on the branch.
        assert gh.commit_count() == commits_before + 1
    else:
        assert gh.commit_count() == commits_before == 1  # the branch already had these files


def test_rerun_with_changed_files_adds_one_fast_forward_commit(gh, clock):
    publisher(clock)(request())
    first = gh.refs[f"heads/{BRANCH}"]
    publisher(clock)(request({**FILES, "network.tf": "# changed\n"}))
    head = gh.commits[gh.refs[f"heads/{BRANCH}"]]
    assert head["parents"] == [first] and gh.commit_count() == 2 and len(gh.prs) == 1
    assert ("PATCH", f"/git/refs/heads/{BRANCH}") in gh.calls


def test_rerun_on_a_branch_someone_else_pushed_to_builds_on_its_head(gh, clock):
    publisher(clock)(request())
    # Another person's commit on the infrapilot branch: a file outside our folder,
    # and an edit to a generated file inside it.
    foreign = gh.push({"docs/notes.md": "their notes", f"{FOLDER}/network.tf": "# their edit\n"})
    gh.calls.clear()

    pr = publisher(clock)(request())  # the rerun

    head = gh.commits[gh.refs[f"heads/{BRANCH}"]]
    assert head["parents"] == [foreign]  # built on the branch head, not on the default branch
    files = gh.branch_files()
    assert files["docs/notes.md"] == gh._blob("their notes")  # their outside file is kept
    assert files[f"{FOLDER}/network.tf"] == gh._blob("# net\n")  # the generated file is ours again
    assert ("GET", "/git/commits/" + foreign) in gh.calls
    assert ("GET", "/git/ref/heads/trunk") not in gh.calls  # the default branch is not the base
    assert ("PATCH", f"/git/refs/heads/{BRANCH}") in gh.calls  # a fast-forward update, no force
    assert pr.number == 10 and len(gh.prs) == 1


def _move_branch_on_patch(gh, times: int):
    """The branch moves (someone pushes) just before each of the first `times` PATCHes."""
    left = [times]

    def hook(method, path, body):
        if method == "PATCH" and left[0] > 0:
            left[0] -= 1
            gh.push({f"other/file{left[0]}.txt": "x"})

    gh.before = hook


def test_non_fast_forward_update_rereads_the_branch_and_retries_once(gh, clock):
    publisher(clock)(request())
    _move_branch_on_patch(gh, times=1)
    gh.calls.clear()
    publisher(clock)(request({**FILES, "network.tf": "# changed\n"}))
    assert gh.calls.count(("PATCH", f"/git/refs/heads/{BRANCH}")) == 2  # 422, then accepted
    assert gh.calls.count(("POST", "/git/commits")) == 2  # the commit is rebuilt on the new head
    files = gh.branch_files()
    assert files[f"{FOLDER}/network.tf"] == gh._blob("# changed\n")
    assert files["other/file0.txt"] == gh._blob("x")  # the commit that moved the branch is kept


def test_branch_that_keeps_moving_gives_up_after_one_retry(gh, clock):
    publisher(clock)(request())
    _move_branch_on_patch(gh, times=5)
    gh.calls.clear()
    err = error_of(lambda: publisher(clock)(request({**FILES, "network.tf": "# changed\n"})))
    assert (err.cls, err.message) == ("branch_changed", "the branch changed while publishing; approve again")
    assert gh.calls.count(("PATCH", f"/git/refs/heads/{BRANCH}")) == 2
    assert ("POST", "/pulls") not in gh.calls and clock.sleeps == []


# --- the folder: only generated files are deleted ----------------------------------------


def test_stale_generated_files_are_deleted_and_user_files_kept(clock):
    existing = {f"{FOLDER}/{n}": "old" for n in
                ["versions.tf", "network.tf", "README.md", "database.tf", "service_api.tf",
                 "backend.tf", "terraform.tfvars", "notes.md", "service_api.tf.bak"]}
    existing[f"{FOLDER}/modules/x.tf"] = "user module"  # a subfolder: never touched
    existing["README.md"] = "repo readme"
    fake = FakeGitHub(repo_files=existing)
    with respx.mock() as mock:
        mock.route(host="api.github.com").mock(side_effect=fake.handle)
        publisher(clock)(request())
    files = fake.branch_files()
    # Generated names this run does not produce: deleted.
    assert f"{FOLDER}/database.tf" not in files and f"{FOLDER}/service_api.tf" not in files
    # The user's own files: kept unchanged.
    for kept in ["backend.tf", "terraform.tfvars", "notes.md", "service_api.tf.bak", "modules/x.tf"]:
        assert files[f"{FOLDER}/{kept}"] == fake._blob("user module" if kept == "modules/x.tf" else "old")
    assert files["README.md"] == fake._blob("repo readme")
    # This run's files: replaced.
    assert files[f"{FOLDER}/network.tf"] == fake._blob("# net\n")


@pytest.mark.parametrize("name,generated", [
    ("versions.tf", True), ("outputs.tf", True), ("README.md", True), ("service_api.tf", True),
    ("service_web-2.tf", True), ("backend.tf", False), ("terraform.tfvars", False),
    ("service_.tf", False), ("service_api.tf.bak", False), ("readme.md", False), ("main.tf", False),
])
def test_is_generated_name(name, generated):
    assert is_generated_name(name) is generated


@pytest.mark.parametrize("name,pid,folder", [
    ("Shop Data", 3, "infra/shop-data-3"),
    ("  Ünïcödé--Café!! ", 12, "infra/unicode-cafe-12"),
    ("../../etc/passwd", 5, "infra/etc-passwd-5"),
    ("日本", 7, "infra/project-7"),
    ("x" * 100, 1, "infra/" + "x" * 40 + "-1"),
    ("a" * 39 + "-b", 2, "infra/" + "a" * 39 + "-2"),  # cut at 40 leaves a trailing "-": stripped
])
def test_project_folder(name, pid, folder):
    out = project_folder(name, pid)
    assert out == folder and re.fullmatch(r"infra/[a-z0-9-]+-\d+", out)


# --- retries --------------------------------------------------------------------------------


def test_rate_limit_then_success(gh, clock):
    gh.inject[("POST", "/git/commits")] = [httpx.Response(429, headers={"retry-after": "7"},
                                                          json={"message": "secondary rate limit"})]
    assert publisher(clock)(request()).number == 10
    assert clock.sleeps == [7.0] and gh.commit_count() == 1


def test_primary_rate_limit_waits_until_reset(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(403, headers={"x-ratelimit-remaining": "0",
                                                          "x-ratelimit-reset": str(int(clock.now) + 12)},
                                            json={"message": "API rate limit exceeded"})]
    assert publisher(clock)(request()).number == 10
    assert clock.sleeps == [12.0]


def test_rate_limit_longer_than_the_budget_fails_without_waiting(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(429, headers={"retry-after": "3600"})]
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "github_rate_limited" and clock.sleeps == []


def test_5xx_and_network_errors_are_retried_with_backoff(gh, clock):
    gh.inject[("POST", "/git/trees")] = [httpx.Response(502), httpx.ConnectError("refused"),
                                         httpx.ReadTimeout("slow")]
    assert publisher(clock)(request()).number == 10
    assert clock.sleeps == [1.0, 2.0, 4.0]


def test_5xx_until_retries_run_out_is_unavailable(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(503)] * 4
    err = error_of(lambda: publisher(clock)(request()))
    assert err.cls == "github_unavailable" and "503" in err.message
    assert clock.sleeps == [1.0, 2.0, 4.0] and len(gh.calls) == 4


def test_whole_publish_stops_at_the_time_budget(gh, clock):
    gh.inject[("GET", R)] = [httpx.Response(500)] * 4
    err = error_of(lambda: publisher(clock, budget_s=2.5)(request()))
    assert err.cls == "github_unavailable"
    assert clock.sleeps == [1.0]  # the next 2 s wait would pass the 2.5 s budget


# --- the token --------------------------------------------------------------------------


def test_missing_token_publisher():
    err = error_of(lambda: not_configured(request()))
    assert (err.cls, err.message) == ("github_not_configured", "GitHub token not configured")


def test_token_never_appears_in_logs_errors_or_repr(gh, clock, caplog):
    caplog.set_level(logging.DEBUG)  # every logger, httpx included
    pub = publisher(clock)
    messages = []
    scenarios = [
        [httpx.Response(401, json={"message": "Bad credentials"})],
        [httpx.Response(403, json={"message": "Forbidden"})],
        [httpx.Response(404, json={"message": "Not Found"})],
        [httpx.Response(500)] * 4,
        [httpx.ConnectError(f"refused (Authorization: Bearer {'x' * 4})")] * 4,
        [httpx.Response(422, json={"message": "Validation Failed"})],
    ]
    for responses in scenarios:
        gh.inject[("GET", R)] = list(responses)
        with pytest.raises(PublishError) as exc:
            pub(request())
        messages += [str(exc.value), exc.value.message, repr(exc.value)]
    gh.inject.clear()
    pub(request())  # and a success
    assert caplog.records, "httpx should have logged the requests"
    assert all(TOKEN not in m for m in messages)
    assert TOKEN not in caplog.text and TOKEN not in repr(pub)
    assert "**********" in repr(SecretStr(TOKEN))  # the setting type hides it too
