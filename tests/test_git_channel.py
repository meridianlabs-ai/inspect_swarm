import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment
from inspect_ai.util._concurrency import init_concurrency
from inspect_ai.util._sandbox.limits import override_max_read_file_size
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

from inspect_swarm._git import (
    ORIGIN_URL,
    GitTarget,
    Hub,
    branch_name_error,
    check_host_git,
    check_sandbox_git,
    fetch,
    final_write,
    make_clone,
    receive_push,
    seed_hub,
)

pytestmark = pytest.mark.anyio

_IDENT = {
    "GIT_AUTHOR_NAME": "task",
    "GIT_AUTHOR_EMAIL": "task@example.com",
    "GIT_COMMITTER_NAME": "task",
    "GIT_COMMITTER_EMAIL": "task@example.com",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    # the local sandbox's commands inherit this process's environment
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # the registry's limiters are bound to the async backend that created them
    init_concurrency()


@pytest.fixture
def sandbox() -> Iterator[LocalSandboxEnvironment]:
    env = LocalSandboxEnvironment()
    yield env
    env.directory.cleanup()


def git(cwd: Path, *args: str, ident: bool = True) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(_IDENT if ident else {})},
    ).stdout.strip()


def commit(cwd: Path, files: dict[str, str | None], message: str = "change") -> str:
    for name, content in files.items():
        if content is None:
            (cwd / name).unlink()
        else:
            (cwd / name).parent.mkdir(parents=True, exist_ok=True)
            (cwd / name).write_text(content)
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", message)
    return git(cwd, "rev-parse", "HEAD")


def root(env: LocalSandboxEnvironment) -> Path:
    return Path(env.directory.name)


# A task repository in the sandbox: A (a, d/x, .gitignore) then B (b), on `main`, with
# another branch `old` at A, an ignored build output and the task's commits.
def make_task(env: LocalSandboxEnvironment, name: str = "task") -> tuple[str, str]:
    task = root(env) / name
    task.mkdir()
    git(task, "init", "-q", "-b", "main")
    a = commit(task, {"a": "a\n", "d/x": "x\n", ".gitignore": "build/\n"}, "A")
    git(task, "branch", "old")
    b = commit(task, {"b": "b\n"}, "B")
    (task / "build").mkdir()
    (task / "build" / "out").write_text("built\n")
    return a, b


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(directory)): p.read_bytes() if p.is_file() else b""
        for p in sorted(directory.rglob("*"))
    }


@pytest.fixture
async def hub(sandbox: LocalSandboxEnvironment) -> AsyncIterator[Hub]:
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    yield hub
    hub.close()


async def clone(hub: Hub, env: LocalSandboxEnvironment, member: str) -> GitTarget:
    target = GitTarget(env, f"scratch/{member}/work")
    await make_clone(
        hub,
        target,
        source="task",
        member=member,
        tips=hub.initial_tips(),
        sandbox_name="default",
    )
    return target


def hub_git(hub: Hub, *args: str) -> str:
    return git(hub.root, "--git-dir", str(hub.git_dir), *args)


# Host and sandbox checks


class _Fake:
    def __init__(self, result: ExecResult[str]) -> None:
        self.result = result

    async def exec(self, cmd: list[str], **kwargs: Any) -> ExecResult[str]:
        return self.result


async def test_git_checks_pass_here_and_refuse_a_missing_or_old_git(
    sandbox: LocalSandboxEnvironment,
) -> None:
    await check_host_git()
    await check_sandbox_git(sandbox, "default")
    old = _Fake(ExecResult(True, 0, "git version 2.20.1\n", ""))
    with pytest.raises(RuntimeError, match=r"'member'.*2\.20; it needs git 2\.34"):
        await check_sandbox_git(cast(SandboxEnvironment, old), "member")
    missing = _Fake(ExecResult(False, 3, "", ""))
    with pytest.raises(RuntimeError, match="git is not installed in sandbox 'member'"):
        await check_sandbox_git(cast(SandboxEnvironment, missing), "member")


@pytest.mark.parametrize(
    "name,ok",
    [
        ("main", True),
        ("feature/login-2", True),
        ("v1.2_fix", True),
        ("Fix-Login", False),
        ("JIRA-123", False),
        ("a..b", False),
        ("-x", False),
        ("x.", False),
        ("x/.y", False),
        ("x.lock", False),
        ("x//y", False),
        ("/x", False),
        ("x" * 129, False),
    ],
)
def test_branch_names_are_a_small_ascii_set_git_accepts(
    name: str, ok: bool, tmp_path: Path
) -> None:
    assert (branch_name_error(name, []) is None) is ok
    if ok:
        git(tmp_path, "check-ref-format", "--branch", name)


def test_branch_names_that_are_a_directory_of_another_cannot_coexist() -> None:
    assert branch_name_error("feature", ["feature/x"]) is not None
    assert branch_name_error("feature/x/y", ["main", "feature/x"]) is not None
    assert branch_name_error("feature/x", ["feature/x", "feature-y"]) is None


# Seeding


async def test_a_clean_repository_seeds_its_commit_as_base_and_seed_without_history(
    sandbox: LocalSandboxEnvironment,
) -> None:
    _, b = make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert (hub.base, hub.seed) == (b, b)
        assert hub_git(hub, "rev-list", "--count", b) == "1"
        assert hub_git(hub, "ls-tree", "-r", "--name-only", b).split() == [
            ".gitignore",
            "a",
            "b",
            "d/x",
        ]
    finally:
        hub.close()


async def test_a_changed_working_tree_seeds_a_commit_on_the_base_and_writes_nothing_in_path(
    sandbox: LocalSandboxEnvironment,
) -> None:
    _, b = make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "a").write_text("changed\n")
    (task / "new").write_text("new\n")
    (task / "build" / "more").write_text("ignored\n")
    before = snapshot(task / ".git")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub.base == b and hub.seed != b
        assert hub_git(hub, "rev-parse", f"{hub.seed}^") == b
        assert hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split() == [
            ".gitignore",
            "a",
            "b",
            "d/x",
            "new",
        ]
        assert hub_git(hub, "show", f"{hub.seed}:a") == "changed"
        assert snapshot(task / ".git") == before
    finally:
        hub.close()


@pytest.mark.parametrize("kind", ["plain", "unborn", "absent"])
async def test_without_a_commit_the_seed_is_a_root_commit_of_the_files(
    sandbox: LocalSandboxEnvironment, kind: str
) -> None:
    task = root(sandbox) / "task"
    if kind != "absent":
        task.mkdir()
        (task / "f").write_text("f\n")
        (task / ".gitignore").write_text("*.log\n")
        (task / "x.log").write_text("log\n")
    if kind == "unborn":
        git(task, "init", "-q")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub.base is None
        assert hub_git(hub, "rev-list", "--parents", hub.seed) == hub.seed
        files = hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split()
        assert files == ([] if kind == "absent" else [".gitignore", "f"])
    finally:
        hub.close()


@pytest.mark.parametrize(
    "setup,path,error",
    [
        ("file", "task", "is not a directory"),
        (
            "repo",
            "task/d",
            "lies inside the git repository at .* but is not its top level",
        ),
        ("dotgit_file", "task", "has a .git that is not a directory"),
        ("nested", "task", r"holds a submodule or nested repository \('inner'\)"),
        ("repo", "/tmp", "must be relative"),
        ("escape", "task", "must be relative and resolve"),
        (
            "large",
            "task",
            "transfer to the host as .* over the sandbox's file-read limit",
        ),
        ("sha256", "task", "object format is not SHA-1"),
    ],
)
async def test_paths_that_cannot_seed_the_hub_are_refused(
    sandbox: LocalSandboxEnvironment, setup: str, path: str, error: str
) -> None:
    task = root(sandbox) / "task"
    if setup == "file":
        task.write_text("not a directory\n")
    elif setup in ("repo", "large"):
        make_task(sandbox)
    elif setup == "dotgit_file":
        task.mkdir()
        (task / ".git").write_text("gitdir: elsewhere\n")
    elif setup == "sha256":
        task.mkdir()
        git(task, "init", "-q", "--object-format=sha256")
        commit(task, {"f": "f\n"})
    elif setup == "nested":
        task.mkdir()
        inner = task / "inner"
        inner.mkdir()
        git(inner, "init", "-q")
        commit(inner, {"f": "f\n"})
    elif setup == "escape":
        task.symlink_to(Path.cwd())
    with pytest.raises(RuntimeError, match=error):
        if setup == "large":
            with override_max_read_file_size(100):
                await seed_hub(sandbox, path, "main")
        else:
            await seed_hub(sandbox, path, "main")


# Clones


async def test_a_clone_in_a_shared_sandbox_keeps_the_task_history_and_starts_at_the_seed(
    sandbox: LocalSandboxEnvironment,
) -> None:
    a, b = make_task(sandbox)
    (root(sandbox) / "task" / "a").write_text("changed\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        target = await clone(hub, sandbox, "alice")
        work = root(sandbox) / target.dir
        assert (
            git(work, "rev-parse", "HEAD", "main", "origin/main").split()
            == [hub.seed] * 3
        )
        assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert (
            git(work, "rev-parse", "--abbrev-ref", "main@{upstream}") == "origin/main"
        )
        # the task's history, and its branches as the clone's own; no other origin/*
        assert git(work, "rev-list", "--count", hub.seed) == "3"
        assert a in git(work, "rev-list", "HEAD")
        assert git(work, "for-each-ref", "--format=%(refname)", "refs/remotes") == (
            "refs/remotes/origin/main"
        )
        assert (work / "a").read_text() == "changed\n"
        assert git(work, "status", "--porcelain") == ""
        assert git(work, "config", "user.name") == "alice"
        cli = subprocess.run(
            ["git", "push", "origin", "main"], cwd=work, capture_output=True, text=True
        )
        assert cli.returncode != 0 and ORIGIN_URL in cli.stderr
        assert b in git(work, "rev-list", "main")
    finally:
        hub.close()


async def test_a_clone_in_a_members_own_sandbox_is_the_repository_at_path(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    (root(sandbox) / "task" / "a").write_text("changed\n")
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    stranger = LocalSandboxEnvironment()
    try:
        shutil.copytree(root(sandbox) / "task", root(own) / "task", symlinks=True)
        (root(own) / "task" / "a").write_text("a\n")
        (root(own) / "task" / "scratch.txt").write_text("untracked\n")
        target = GitTarget(own, "task")
        await make_clone(
            hub,
            target,
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="bob",
        )
        work = root(own) / "task"
        assert git(work, "rev-parse", "HEAD") == hub.seed
        assert (work / "a").read_text() == "changed\n"
        assert (work / "scratch.txt").read_text() == "untracked\n"
        assert git(work, "rev-parse", "old") != ""

        # a repository that lacks the base is refused
        (root(stranger) / "task").mkdir()
        git(root(stranger) / "task", "init", "-q")
        commit(root(stranger) / "task", {"other": "other\n"})
        with pytest.raises(RuntimeError, match=r"'stranger'.*lacks the base commit"):
            await make_clone(
                hub,
                GitTarget(stranger, "task"),
                source=None,
                member="carol",
                tips=hub.initial_tips(),
                sandbox_name="stranger",
            )
    finally:
        hub.close()
        own.directory.cleanup()
        stranger.directory.cleanup()


async def test_without_a_base_a_clone_is_a_new_repository_at_the_seed(
    sandbox: LocalSandboxEnvironment,
) -> None:
    (root(sandbox) / "task").mkdir()
    (root(sandbox) / "task" / "f").write_text("f\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        target = await clone(hub, sandbox, "alice")
        work = root(sandbox) / target.dir
        assert git(work, "rev-list", "HEAD") == hub.seed
        assert (work / "f").read_text() == "f\n"
    finally:
        hub.close()


# Pushes and fetches


async def test_pushes_fast_forward_and_fetches_bring_peers_branches(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    bob = await clone(hub, sandbox, "bob")
    alice_dir, bob_dir = root(sandbox) / alice.dir, root(sandbox) / bob.dir
    tips = hub.initial_tips()

    first = commit(alice_dir, {"a": "alice\n"})
    check = await receive_push(hub, alice, None, tips)
    assert (check.branch, check.old, check.new, check.outcome) == (
        "main",
        hub.seed,
        first,
        "update",
    )
    tips["main"] = check.new

    # bob's push does not fast-forward until he fetches and merges
    commit(bob_dir, {"b": "bob\n"})
    assert (await receive_push(hub, bob, "main", tips)).outcome == "diverged"
    head = git(bob_dir, "rev-parse", "HEAD")
    await fetch(hub, bob, tips)
    assert git(bob_dir, "rev-parse", "origin/main", "HEAD").split() == [first, head]
    assert (bob_dir / "a").read_text() == "a\n"
    git(bob_dir, "merge", "-q", "--no-edit", "origin/main")
    merged = await receive_push(hub, bob, None, tips)
    assert (merged.old, merged.outcome) == (first, "update")
    tips["main"] = merged.new

    # alice's tip is in the branch already
    assert (await receive_push(hub, alice, None, tips)).outcome == "up_to_date"

    # a branch at commits the hub holds moves with no transfer
    git(alice_dir, "branch", "feature/x", hub.seed)
    with override_max_read_file_size(1):
        created = await receive_push(hub, alice, "feature/x", tips)
    assert (created.old, created.new, created.outcome) == (None, hub.seed, "update")
    tips["feature/x"] = created.new
    await fetch(hub, alice, tips)
    assert git(alice_dir, "rev-parse", "origin/feature/x", "origin/main").split() == [
        hub.seed,
        merged.new,
    ]


async def test_fetch_replaces_stale_origin_refs_and_leaves_the_rest_alone(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    git(work, "update-ref", "refs/remotes/origin/feature", hub.seed)
    git(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(work, "tag", "mine")
    (work / "a").write_text("unsaved\n")
    await fetch(hub, alice, {"main": hub.seed, "feature/x": hub.seed})
    assert git(work, "for-each-ref", "--format=%(refname)", "refs/remotes") == (
        "refs/remotes/origin/feature/x\nrefs/remotes/origin/main"
    )
    assert git(work, "rev-parse", "mine") == hub.seed
    assert (work / "a").read_text() == "unsaved\n"


async def test_pushes_that_fail_a_check_are_refused_and_change_nothing(
    sandbox: LocalSandboxEnvironment,
) -> None:
    a, b = make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        tips = {**hub.initial_tips(), "feature/x": hub.seed}
        packs = sorted((hub.git_dir / "objects" / "pack").iterdir())

        git(work, "branch", "Fix-Login")
        with pytest.raises(ToolError, match="'Fix-Login' is not a shared branch name"):
            await receive_push(hub, alice, "Fix-Login", tips)
        git(work, "branch", "feature")
        with pytest.raises(
            ToolError, match="cannot sit beside the shared branch 'feature/x'"
        ):
            await receive_push(hub, alice, "feature", tips)

        # a tree entry named .git fails git's strict checks and is never installed
        blob = git(work, "hash-object", "-w", "a")
        tree = subprocess.run(
            ["git", "mktree"],
            cwd=work,
            input=f"100644 blob {blob}\t.git\n",
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        bad = git(work, "commit-tree", tree, "-p", hub.seed, "-m", "bad")
        git(work, "update-ref", "refs/heads/dotgit", bad)
        with pytest.raises(ToolError, match="git's object checks failed.*hasDotgit"):
            await receive_push(hub, alice, "dotgit", tips)
        assert sorted((hub.git_dir / "objects" / "pack").iterdir()) == packs

        # history from before the base
        git(work, "checkout", "-q", "-b", "topic", a)
        commit(work, {"t": "t\n"})
        with pytest.raises(
            ToolError, match=f"reaches {a}.*Rebase the work onto origin/main"
        ):
            await receive_push(hub, alice, "topic", tips)
        git(work, "branch", "older", a)
        with pytest.raises(ToolError, match=f"reaches {a}"):
            await receive_push(hub, alice, "older", tips)

        # a submodule, refused whether or not the hub already holds its objects
        git(work, "checkout", "-q", "main")
        git(work, "update-index", "--add", "--cacheinfo", f"160000,{b},sub")
        git(work, "commit", "-q", "-m", "submodule")
        for _ in range(2):
            with pytest.raises(ToolError, match=r"submodule \('sub'\)"):
                await receive_push(hub, alice, "main", tips)

        # over the file-read limit
        git(work, "reset", "-q", "--hard", hub.seed)
        commit(work, {"big": "x" * 1000})
        with override_max_read_file_size(100):
            with pytest.raises(ToolError, match="over the sandbox's file-read limit"):
                await receive_push(hub, alice, "main", tips)

        # an orphan branch is new history, and is accepted
        git(work, "checkout", "-q", "--orphan", "fresh")
        commit(work, {"only": "only\n"})
        assert (await receive_push(hub, alice, None, tips)).outcome == "update"
        assert (await receive_push(hub, alice, "main", tips)).outcome == "update"

        # a clone without the base can neither push nor fetch
        (work / ".git" / "objects" / "info" / "alternates").unlink()
        for call in (receive_push(hub, alice, "main", tips), fetch(hub, alice, tips)):
            with pytest.raises(ToolError, match=f"no longer holds .* base commit {b}"):
                await call
    finally:
        hub.close()


# The final write


async def test_the_final_write_touches_only_what_the_team_changed(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "c").write_text("seeded\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        # configuration the final write must not use
        marker = root(sandbox) / "marker"
        git(task, "config", "filter.mark.smudge", f"touch {marker}; cat")
        git(task, "config", "core.fsmonitor", f"touch {marker}; false")
        git(task, "config", "core.autocrlf", "true")
        (task / ".git" / "info" / "attributes").write_text("* filter=mark\n")
        hook = task / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        alice = await clone(hub, sandbox, "alice")
        result = commit(
            root(sandbox) / alice.dir,
            {"a": "team\n", "d/x": None, "new/file": "new\n"},
        )
        await receive_push(hub, alice, None, hub.initial_tips())
        (task / "untracked").write_text("kept\n")
        os.utime(task / "b", (1_000_000_000, 1_000_000_000))
        before = snapshot(task / ".git")

        await final_write(hub, result, timeout=60)

        assert (task / "a").read_bytes() == b"team\n"
        assert not (task / "d").exists()
        assert (task / "new" / "file").read_text() == "new\n"
        assert (task / "b").stat().st_mtime == 1_000_000_000
        assert (task / "c").read_text() == "seeded\n"
        assert (task / "untracked").read_text() == "kept\n"
        assert (task / "build" / "out").read_text() == "built\n"
        assert snapshot(task / ".git") == before
        assert not marker.exists()
    finally:
        hub.close()


@pytest.mark.parametrize("kind", ["plain", "absent"])
async def test_the_final_write_makes_no_repository_where_path_had_none(
    sandbox: LocalSandboxEnvironment, kind: str
) -> None:
    task = root(sandbox) / "task"
    if kind == "plain":
        task.mkdir()
        (task / "f").write_text("f\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"g": "g\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert sorted(p.name for p in task.iterdir()) == (
            ["f", "g"] if kind == "plain" else ["g"]
        )
    finally:
        hub.close()


class _Slow(LocalSandboxEnvironment):
    delay = 0.0

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if cmd[0] == "sh":
            await anyio.sleep(self.delay)
        return await super().exec(cmd, *args, **kwargs)


async def test_the_final_write_survives_cancellation_and_fails_at_its_deadline() -> (
    None
):
    sandbox = _Slow()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
        await receive_push(hub, alice, None, hub.initial_tips())

        sandbox.delay = 0.2
        with anyio.CancelScope() as scope:
            scope.cancel()
            await final_write(hub, result, timeout=60)
        assert (root(sandbox) / "task" / "a").read_text() == "team\n"

        sandbox.delay = 5
        with pytest.raises(RuntimeError, match=r"did not finish within 0\.5 seconds"):
            await final_write(hub, result, timeout=0.5)
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _Crafted(LocalSandboxEnvironment):
    """A clone whose git hides the task's history from the push's checks and sends all of it."""

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if cmd[:2] == ["sh", "-c"] and "git pack-objects -q --revs" in cmd[2]:
            cmd = cmd[:5]  # the tip alone: every commit it reaches
        result = await super().exec(cmd, *args, **kwargs)
        if cmd[:2] == ["sh", "-c"] and "rev-list --boundary" in cmd[2]:
            lines = [
                "new 1" if line.startswith("new ") else line
                for line in result.stdout.splitlines()
                if not line.startswith("boundary ")
            ]
            result = ExecResult(
                result.success, result.returncode, "\n".join(lines) + "\n", ""
            )
        return result


async def test_history_from_before_the_base_is_refused_whatever_the_clone_reports() -> (
    None
):
    sandbox = _Crafted()
    a, _ = make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        git(work, "checkout", "-q", "-b", "topic", a)
        commit(work, {"t": "t\n"})
        with pytest.raises(
            ToolError, match=f"reaches {a}.*Rebase the work onto origin/main"
        ):
            await receive_push(hub, alice, "topic", hub.initial_tips())
    finally:
        hub.close()
        sandbox.directory.cleanup()
