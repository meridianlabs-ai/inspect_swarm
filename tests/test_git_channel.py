import os
import random
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import IO, Any, TypeVar, cast

import anyio
import pytest
from inspect_ai import Task, eval  # pyright: ignore[reportUnknownVariableType]
from inspect_ai.dataset import Sample
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment
from inspect_ai.util import sandbox as sample_sandbox
from inspect_ai.util._concurrency import init_concurrency
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._sandbox.identity import sandbox_identity
from inspect_ai.util._sandbox.limits import override_max_read_file_size
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

import inspect_swarm._git as git_channel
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

_S = TypeVar("_S", bound=SandboxEnvironment)

_IDENT = {
    "GIT_AUTHOR_NAME": "task",
    "GIT_AUTHOR_EMAIL": "task@example.com",
    "GIT_COMMITTER_NAME": "task",
    "GIT_COMMITTER_EMAIL": "task@example.com",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    # the local sandbox's commands inherit this process's environment
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # nor the account's ignore and attributes files, which git finds below it
    monkeypatch.setenv("XDG_CONFIG_HOME", os.devnull)
    # the registry's limiters are bound to the async backend that created them
    init_concurrency()


class _Recording(LocalSandboxEnvironment):
    """A local sandbox that records the size of each file written into it and of each command's binary input, and which of `probes` exist after each command."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[int] = []
        self.probes: list[Path] = []
        self.seen: set[Path] = set()

    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        self.sent.append(len(contents))
        await super().write_file(file, contents, user=user)

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if isinstance(kwargs.get("input"), bytes):
            self.sent.append(len(kwargs["input"]))
        result = await super().exec(cmd, *args, **kwargs)
        self.seen.update(p for p in self.probes if p.exists())
        return result


# the script of a shell command the channel runs, or ""
def _script(cmd: list[str]) -> str:
    return cmd[2] if len(cmd) > 2 and cmd[1] == "-c" else ""


@pytest.fixture
def sandbox() -> Iterator[_Recording]:
    env = _Recording()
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


# every file's content and every entry's modification time, but for the objects'
# times when `object_times` is False
def snapshot(
    directory: Path, object_times: bool = True
) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(directory)): (
            p.read_bytes() if p.is_file() else b"",
            p.stat().st_mtime_ns
            if object_times or p.relative_to(directory).parts[0] != "objects"
            else 0,
        )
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
    missing = _Fake(ExecResult(False, 3, "inspect-swarm-no-git\n", ""))
    with pytest.raises(RuntimeError, match="git is not installed in sandbox 'member'"):
        await check_sandbox_git(cast(SandboxEnvironment, missing), "member")


async def test_a_sandbox_git_that_fails_to_run_keeps_its_message(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a git that exits with the status the check gives a missing git
    (tmp_path / "git").write_text("#!/bin/sh\necho 'broken install' >&2\nexit 3\n")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(
        RuntimeError, match="could not run git in sandbox 'member': broken install"
    ):
        await check_sandbox_git(sandbox, "member")


async def test_a_host_git_that_fails_to_run_is_a_startup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "git").write_text("#!/bin/sh\necho 'broken install' >&2\nexit 1\n")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(
        RuntimeError,
        match="git channel: could not run git on the swarm's host: .*broken install",
    ):
        await check_host_git()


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


async def test_without_an_index_the_seed_stages_the_files_as_git_add_does(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    # a tracked file the ignore rules match
    git(task, "add", "-f", "build/out")
    base = commit(task, {}, "C")
    (task / ".git" / "index").unlink()
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub.base == base
        assert "build/out" not in hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed)
    finally:
        hub.close()


async def test_a_repository_whose_index_is_no_longer_split_seeds_the_hub(
    sandbox: LocalSandboxEnvironment,
) -> None:
    _, b = make_task(sandbox)
    task = root(sandbox) / "task"
    git(task, "update-index", "--split-index")
    git(task, "update-index", "--no-split-index")
    assert any(f.name.startswith("sharedindex.") for f in (task / ".git").iterdir())
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert (hub.base, hub.seed) == (b, b)
    finally:
        hub.close()


async def test_seeding_runs_as_the_sandboxs_own_user_whatever_the_callers_identity(
    sandbox: LocalSandboxEnvironment,
) -> None:
    proxy = SandboxEnvironmentProxy(sandbox)
    _, b = make_task(sandbox)
    elsewhere = root(sandbox) / "elsewhere"
    elsewhere.mkdir()
    environments = sandbox_environments_context_var.set({"default": proxy})
    default = sandbox_default_context_var.set("default")
    try:
        with sandbox_identity("nobody", cwd=str(elsewhere)):
            hub = await seed_hub(proxy, "task", "main")
    finally:
        sandbox_default_context_var.reset(default)
        sandbox_environments_context_var.reset(environments)
    try:
        assert hub.base == b
    finally:
        hub.close()


async def test_a_changed_working_tree_seeds_a_commit_on_the_base_and_writes_nothing_in_path(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, b = make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "a").write_text("changed\n")
    (task / "new").write_text("new\n")
    (task / "build" / "more").write_text("ignored\n")
    # an ignored file the task staged, then changed: tracked, so staged as it is now
    (task / "build" / "staged").write_text("staged\n")
    git(task, "add", "-f", "build/staged")
    (task / "build" / "staged").write_text("changed after staging\n")
    # a hook that staging would run, and the repository's own ignore rules
    marker = root(sandbox) / "marker"
    hook = task / ".git" / "hooks" / "post-index-change"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    (task / ".git" / "info" / "exclude").write_text("secret\n")
    (task / "secret").write_text("excluded\n")
    excludes = root(sandbox) / "excludes"
    excludes.write_text("extra\n")
    git(task, "config", "core.excludesFile", str(excludes))
    (task / "extra").write_text("excluded by the repository's own setting\n")
    before = snapshot(task / ".git", object_times=False)
    with monkeypatch.context() as env:
        # git environment the sandbox's commands inherit, pointing at the task's files,
        # and a setting that would run the hook
        env.setenv("GIT_OBJECT_DIRECTORY", str(task / ".git" / "objects"))
        env.setenv("GIT_INDEX_FILE", str(task / ".git" / "index"))
        env.setenv(
            "GIT_CONFIG_PARAMETERS", f"'core.hooksPath={task / '.git' / 'hooks'}'"
        )
        hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub.base == b and hub.seed != b
        assert hub_git(hub, "rev-parse", f"{hub.seed}^") == b
        assert hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split() == [
            ".gitignore",
            "a",
            "b",
            "build/staged",
            "d/x",
            "new",
        ]
        assert hub_git(hub, "show", f"{hub.seed}:a") == "changed"
        assert hub_git(hub, "show", f"{hub.seed}:build/staged") == (
            "changed after staging"
        )
        assert snapshot(task / ".git", object_times=False) == before
        assert not marker.exists()
    finally:
        hub.close()


@pytest.mark.skipif(
    os.geteuid() != 0, reason="needs root to give the repository another owner"
)
async def test_seeding_refuses_a_repository_another_user_owns(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    for path in [task, *task.rglob("*")]:
        os.lchown(path, 12345, 12345)
    with pytest.raises(RuntimeError, match=r"'task'.*\(uid 0\) does not own"):
        await seed_hub(sandbox, "task", "main")


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to mount a file system")
async def test_seeding_refuses_a_mount_inside_a_repository(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    inner = root(sandbox) / "task" / "mnt"
    inner.mkdir()
    if subprocess.run(["mount", "-t", "tmpfs", "tmpfs", str(inner)]).returncode != 0:
        pytest.skip("this sandbox cannot mount a file system")
    try:
        (inner / "f").write_text("f\n")
        with pytest.raises(RuntimeError, match="lies inside the git repository at"):
            await seed_hub(sandbox, "task/mnt", "main")
    finally:
        subprocess.run(["umount", str(inner)], check=True)


@pytest.mark.skipif(
    os.geteuid() != 0, reason="needs root to give a directory another owner"
)
async def test_a_clone_directory_another_user_owns_is_refused_and_left_as_it_was(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    # a directory the member can write in, which another user owns
    work = root(sandbox) / "scratch" / "alice" / "work"
    work.mkdir(parents=True)
    work.chmod(0o777)
    os.chown(work, 12345, 12345)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="belongs to another user"):
            await clone(hub, sandbox, "alice")
        assert list(work.iterdir()) == []


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to mount a file system")
async def test_a_push_finds_a_branch_by_its_exact_name_on_a_mount_inside_that_ignores_case(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    # the clones' directory on a file system that ignores letter case
    scratch = root(sandbox) / "scratch"
    scratch.mkdir()
    mount = ["mount", "-t", "tmpfs", "-o", "casefold", "tmpfs", str(scratch)]
    if subprocess.run(mount).returncode != 0:
        pytest.skip("this sandbox cannot mount a file system that ignores case")
    try:
        if subprocess.run(["chattr", "+F", str(scratch)]).returncode != 0:
            pytest.skip("this sandbox cannot make a directory ignore case")
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        git(work, "branch", "Feature")
        with pytest.raises(ToolError, match="the clone has no branch named feature"):
            await receive_push(hub, alice, "feature", hub.initial_tips())
        git(work, "branch", "-D", "Feature")
        tip = commit(work, {"a": "member\n"})
        git(work, "branch", "feature", tip)
        check = await receive_push(hub, alice, "feature", hub.initial_tips())
        assert (check.branch, check.new, check.outcome) == ("feature", tip, "update")
    finally:
        subprocess.run(["umount", str(scratch)], check=True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
async def test_seeding_refuses_a_path_below_a_git_directory_it_cannot_read(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox, "outer")
    outer = root(sandbox) / "outer"
    (outer / "task").mkdir()
    (outer / "task" / "f").write_text("f\n")
    before = snapshot(outer / ".git")
    (outer / ".git").chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="whose .git git cannot read"):
            await seed_hub(sandbox, "outer/task", "main")
    finally:
        (outer / ".git").chmod(0o755)
    assert snapshot(outer / ".git") == before


async def test_seeding_refuses_a_path_whose_existing_part_resolves_to_a_line_break(
    sandbox: LocalSandboxEnvironment,
) -> None:
    (root(sandbox) / "a\nb").mkdir()
    (root(sandbox) / "link").symlink_to("a\nb")
    with pytest.raises(RuntimeError, match="a path with a line break"):
        await seed_hub(sandbox, "link/new", "main")


async def test_staging_keeps_line_endings_the_indexed_content_has(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "w").write_bytes(b"one\r\ntwo\r\n")
    commit(task, {})
    # with core.autocrlf, git leaves CRLF alone in a file whose indexed content has it
    git(task, "config", "core.autocrlf", "true")
    (task / "w").write_bytes(b"one\r\nthree\r\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        blob = subprocess.run(
            ["git", "--git-dir", str(hub.git_dir), "cat-file", "blob", f"{hub.seed}:w"],
            check=True,
            capture_output=True,
        ).stdout
        assert blob == b"one\r\nthree\r\n"
    finally:
        hub.close()


async def test_staging_reads_a_file_again_when_the_index_is_as_new_as_it(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    git(task, "config", "core.trustctime", "false")
    then = 1_000_000_000
    os.utime(task / "a", (then, then))
    git(task, "update-index", "--refresh")
    # an edit of the same size that keeps the file's time, in an index as new as the
    # file: git cannot tell from the file's metadata that it changed
    (task / "a").write_text("A\n")
    os.utime(task / "a", (then, then))
    os.utime(task / ".git" / "index", (then, then))
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub_git(hub, "show", f"{hub.seed}:a") == "A"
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
    # the host's stdin holds input no seeding command may read
    read, write = os.pipe()
    os.write(write, b"not a tree entry\n")
    os.close(write)
    saved = os.dup(0)
    os.dup2(read, 0)
    os.close(read)
    try:
        hub = await seed_hub(sandbox, "task", "main")
    finally:
        os.dup2(saved, 0)
        os.close(saved)
    try:
        assert hub.base is None
        assert hub_git(hub, "rev-list", "--parents", hub.seed) == hub.seed
        files = hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split()
        assert files == ([] if kind == "absent" else [".gitignore", "f"])
    finally:
        hub.close()


async def test_an_unborn_branch_seeds_without_a_base_beside_a_tag_named_head(
    sandbox: LocalSandboxEnvironment,
) -> None:
    task = root(sandbox) / "task"
    task.mkdir()
    git(task, "init", "-q", "-b", "main")
    first = commit(task, {"f": "f\n"})
    # a tag git's revision rules take for HEAD while the checked-out branch is unborn,
    # made as git's own tests make it, since git tag refuses the name from git 2.48
    git(task, "update-ref", "refs/tags/HEAD", first)
    git(task, "checkout", "-q", "--orphan", "fresh")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert hub.base is None
        assert hub_git(hub, "rev-list", "--parents", hub.seed) == hub.seed
        assert hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed) == "f"
    finally:
        hub.close()


async def test_seeding_refuses_a_head_that_names_a_malformed_ref_beside_a_tag_named_head(
    sandbox: LocalSandboxEnvironment,
) -> None:
    task = root(sandbox) / "task"
    task.mkdir()
    git(task, "init", "-q", "-b", "main")
    first = commit(task, {"f": "f\n"})
    git(task, "update-ref", "refs/tags/HEAD", first)
    # a ref name git cannot read, so that HEAD is neither a branch nor detached
    (task / ".git" / "HEAD").write_text("ref: refs/heads/../../x\n")
    with pytest.raises(RuntimeError, match="HEAD names no commit git can read"):
        await seed_hub(sandbox, "task", "main")


async def test_temporary_files_stay_outside_path_when_tmpdir_lies_inside_it(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "a").write_text("changed\n")
    (task / "cache").mkdir()
    monkeypatch.setenv("TMPDIR", str(task / "cache"))
    hub = await seed_hub(sandbox, "task", "main")
    try:
        files = hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split()
        assert files == [".gitignore", "a", "b", "d/x"]
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert (task / "a").read_text() == "team\n"
        assert list((task / "cache").iterdir()) == []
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
        (
            "repo",
            "task/d/new",
            "lies inside the git repository at .* but is not its top level",
        ),
        ("repo", "task/.git/objects", "lies inside a git repository's own files"),
        ("repo", "task/.git/new", "lies inside a git repository's own files"),
        ("dotgit_file", "task", "has a .git that is not a directory"),
        ("nested", "task", r"holds a submodule or nested repository \('inner'\)"),
        ("repo", "/tmp", "must be relative"),
        ("escape", "task", "must be relative and resolve"),
        (
            "large",
            "task",
            "transfer to the host as .* over the sandbox's file-read limit",
        ),
        ("sha256", "task", "object format is sha256"),
        ("sha256_unborn", "task", "object format is sha256"),
        ("bad_head", "task", "HEAD names no commit"),
        ("head_elsewhere", "task", "HEAD names no commit"),
        ("line_break", "task\n", "a path with a line break"),
        ("absent", "new\nline", "a path with a line break"),
    ],
)
async def test_paths_that_cannot_seed_the_hub_are_refused(
    sandbox: LocalSandboxEnvironment, setup: str, path: str, error: str
) -> None:
    task = root(sandbox) / "task"
    if setup == "file":
        task.write_text("not a directory\n")
    elif setup in ("repo", "large", "bad_head", "head_elsewhere"):
        make_task(sandbox)
        if setup == "bad_head":
            (task / ".git" / "refs" / "heads" / "main").write_text("1" * 40 + "\n")
        elif setup == "head_elsewhere":
            # a missing ref that is not a branch, in a repository with history
            (task / ".git" / "HEAD").write_text("ref: refs/tags/missing\n")
    elif setup == "line_break":
        (root(sandbox) / path).mkdir()
    elif setup == "dotgit_file":
        task.mkdir()
        (task / ".git").write_text("gitdir: elsewhere\n")
    elif setup.startswith("sha256"):
        task.mkdir()
        git(task, "init", "-q", "--object-format=sha256")
        (task / "f").write_text("f\n")
        if setup == "sha256":
            commit(task, {})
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


@pytest.mark.parametrize(
    "kind", ["repository", "state_name", "unused", "disabled", "outside"]
)
async def test_seeding_refuses_files_a_clean_filter_would_stage(
    sandbox: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    # a clean filter, as Git LFS installs one, or one named as git names an
    # attribute's state
    marker = tmp_path / "marker"
    driver = "set" if kind == "state_name" else "mark"
    # a driver with an empty command, which git does not run
    clean = "" if kind == "disabled" else f"touch {marker}; cat"
    if kind == "outside":
        # the account's configuration, which the channel's git does not read
        config = tmp_path / "gitconfig"
        config.write_text(f'[filter "{driver}"]\n\tclean = "{clean}"\n')
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    else:
        git(task, "config", f"filter.{driver}.clean", clean)
    (task / "x.bin").write_text("x\n")
    if kind != "unused":
        (task / ".gitattributes").write_text(f"*.bin filter={driver}\n")
    if kind in ("repository", "state_name"):
        with pytest.raises(RuntimeError, match=f"select the clean filter {driver} "):
            await seed_hub(sandbox, "task", "main")
    else:
        hub = await seed_hub(sandbox, "task", "main")
        hub.close()
    assert not marker.exists()


class _FilterLookupFails(LocalSandboxEnvironment):
    """A sandbox whose git fails when the seed looks up the configured clean filters."""

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        lookup = "git config --name-only --get-regexp '^filter"
        cmd = [
            part.replace(lookup, "git config --no-such-option '^filter") for part in cmd
        ]
        return await super().exec(cmd, *args, **kwargs)


async def test_seeding_fails_when_it_cannot_look_up_the_clean_filters(
    tmp_path: Path,
) -> None:
    sandbox = _FilterLookupFails()
    try:
        make_task(sandbox)
        task = root(sandbox) / "task"
        marker = tmp_path / "marker"
        git(task, "config", "filter.mark.clean", f"touch {marker}; cat")
        (task / "x.bin").write_text("x\n")
        (task / ".gitattributes").write_text("*.bin filter=mark\n")
        with pytest.raises(RuntimeError, match="could not seed the hub"):
            await seed_hub(sandbox, "task", "main")
        assert not marker.exists()
    finally:
        sandbox.directory.cleanup()


async def test_seeding_runs_no_clean_filter_on_files_git_takes_from_the_index(
    sandbox: LocalSandboxEnvironment, tmp_path: Path
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / ".gitattributes").write_text("*.bin filter=mark\n")
    (task / "kept.bin").write_text("kept\n")
    (task / "gone.bin").write_text("gone\n")
    (task / "link.bin").symlink_to("kept.bin")
    commit(task, {})
    # the files' recorded times are older than the index, so git trusts them
    for name in ("kept.bin", "gone.bin", "link.bin"):
        os.utime(task / name, (1_000_000_000, 1_000_000_000), follow_symlinks=False)
    git(task, "update-index", "-q", "--refresh")
    (task / "gone.bin").unlink()
    # a clean filter, as Git LFS installs one
    marker = tmp_path / "marker"
    git(task, "config", "filter.mark.clean", f"touch {marker}; cat")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        assert not marker.exists()
        files = hub_git(hub, "ls-tree", "-r", "--name-only", hub.seed).split()
        assert "kept.bin" in files and "link.bin" in files
        assert "gone.bin" not in files
    finally:
        hub.close()


async def test_seeding_keeps_a_repositorys_strict_line_ending_safety(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    git(task, "config", "core.safecrlf", "true")
    git(task, "config", "core.autocrlf", "input")
    # a conversion git cannot undo, which its own staging refuses here
    (task / "mixed").write_bytes(b"a\r\nb\n")
    with pytest.raises(RuntimeError, match="CRLF would be replaced by LF"):
        await seed_hub(sandbox, "task", "main")


async def test_seeding_fails_when_git_cannot_tell_whether_a_repository_holds_path(
    sandbox: LocalSandboxEnvironment,
) -> None:
    # a repository around the path that this git refuses to read
    outer = root(sandbox) / "outer"
    (outer / "task").mkdir(parents=True)
    git(outer, "init", "-q")
    git(outer, "config", "core.repositoryformatversion", "99")
    (outer / "task" / "f").write_text("f\n")
    with pytest.raises(
        RuntimeError, match="could not tell whether it lies inside a git repository"
    ):
        await seed_hub(sandbox, "outer/task", "main")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads an unreadable directory")
async def test_seeding_fails_when_git_cannot_read_a_changed_file(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    d = root(sandbox) / "task" / "d"
    (d / "x").write_text("changed\n")
    d.chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="Permission denied"):
            await seed_hub(sandbox, "task", "main")
    finally:
        d.chmod(0o755)


async def test_a_host_failure_while_seeding_names_the_path(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    monkeypatch.setattr(git_channel, "_HOST_TIMEOUT", 1e-9)
    with pytest.raises(
        RuntimeError,
        match="'task' in the default sandbox: git on the host could not seed the hub: TimeoutError",
    ):
        await seed_hub(sandbox, "task", "main")


@pytest.mark.parametrize("kind", ["missing", "none_usable"])
async def test_a_host_that_cannot_make_the_hubs_directory_names_the_path(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    make_task(sandbox)
    if kind == "missing":
        monkeypatch.setattr(tempfile, "tempdir", str(root(sandbox) / "missing"))
    else:
        # the host has no temporary directory it can use, as tempfile reports it

        def none_usable() -> str:
            raise FileNotFoundError("No usable temporary directory found")

        monkeypatch.setattr(tempfile, "gettempdir", none_usable)
    with pytest.raises(
        RuntimeError,
        match="'task' in the default sandbox: the host could not make a directory for the hub: FileNotFoundError",
    ):
        await seed_hub(sandbox, "task", "main")


async def test_seeding_refuses_a_repository_inside_another_repositorys_own_files(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    # a working tree of its own, which git finds first, inside the task's git directory
    inner = root(sandbox) / "task" / ".git" / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    commit(inner, {"f": "f\n"})
    with pytest.raises(RuntimeError, match="lies inside a git repository's own files"):
        await seed_hub(sandbox, "task/.git/inner", "main")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
async def test_seeding_refuses_a_repository_inside_git_files_git_cannot_inspect(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    inner = root(sandbox) / "task" / ".git" / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    commit(inner, {"f": "f\n"})
    head = root(sandbox) / "task" / ".git" / "HEAD"
    head.chmod(0)
    try:
        with pytest.raises(RuntimeError, match="that git cannot inspect"):
            await seed_hub(sandbox, "task/.git/inner", "main")
    finally:
        head.chmod(0o644)


@pytest.mark.parametrize(
    "first,second",
    [("README", "readme"), ("d/e\u0301", "d/\u00e9"), ("D/x", "d/y")],
    ids=["case", "normalization", "directory"],
)
async def test_seeding_refuses_two_paths_that_one_case_folding_entry_would_hold(
    sandbox: LocalSandboxEnvironment, first: str, second: str
) -> None:
    if _ignores_case(root(sandbox)):
        pytest.skip("the file system takes the two names for one entry")
    task = root(sandbox) / "task"
    for name in (first, second):
        (task / name).parent.mkdir(parents=True, exist_ok=True)
        (task / name).write_text(f"{name}\n")
    twins = [first, second] if first != "D/x" else ["D", "d"]
    with pytest.raises(
        RuntimeError, match=f"has {twins[0]!r} and {twins[1]!r}, which match"
    ):
        await seed_hub(sandbox, "task", "main")


async def test_seeding_refuses_a_repository_whose_index_is_not_a_file(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    index = root(sandbox) / "task" / ".git" / "index"
    index.unlink()
    index.mkdir()
    with pytest.raises(RuntimeError, match=r"index \(\.git/index\) is not a file"):
        await seed_hub(sandbox, "task", "main")


async def test_seeding_refuses_a_host_hub_inside_the_local_task(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    inside = root(sandbox) / "task" / "build"
    monkeypatch.setattr(tempfile, "tempdir", str(inside))
    # a time that making or removing an entry there would change
    os.utime(inside, (1, 1))
    changed = inside.stat().st_mtime_ns
    with pytest.raises(
        RuntimeError, match="host's temporary directory .* lies inside it"
    ):
        await seed_hub(sandbox, "task", "main")
    assert list(inside.iterdir()) == [inside / "out"]
    assert inside.stat().st_mtime_ns == changed


# Clones


async def test_a_clone_in_a_shared_sandbox_keeps_the_task_history_and_starts_at_the_seed(
    sandbox: LocalSandboxEnvironment,
) -> None:
    a, b = make_task(sandbox)
    (root(sandbox) / "task" / "a").write_text("changed\n")
    # a tag the clone does not inherit
    git(root(sandbox) / "task", "tag", "origin/main", a)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        target = await clone(hub, sandbox, "alice")
        work = root(sandbox) / target.dir
        assert (
            git(work, "rev-parse", "HEAD", "main", "refs/remotes/origin/main").split()
            == [hub.seed] * 3
        )
        assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert git(work, "rev-parse", "--symbolic-full-name", "main@{upstream}") == (
            "refs/remotes/origin/main"
        )
        # the task's history, through its objects, and none of its refs
        assert git(work, "rev-list", "--count", hub.seed) == "3"
        assert a in git(work, "rev-list", "HEAD")
        assert git(work, "for-each-ref", "--format=%(refname)") == (
            "refs/heads/main\nrefs/remotes/origin/main"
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


async def test_a_clone_in_a_members_own_sandbox_checks_the_seed_out_over_the_images_files(
    sandbox: LocalSandboxEnvironment,
) -> None:
    # a task without a repository, so without a base
    task = root(sandbox) / "task"
    task.mkdir()
    (task / "a").write_text("a\n")
    (task / "run.sh").write_text("echo run\n")
    (task / "run.sh").chmod(0o755)
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    try:
        # the image's copy of the files: one edited, the script without its executable
        # bit, and one the seed does not have
        work = root(own) / "task"
        work.mkdir()
        (work / "a").write_text("stale\n")
        (work / "run.sh").write_text("echo run\n")
        (work / "scratch.txt").write_text("untracked\n")
        target = GitTarget(own, "task")
        await make_clone(
            hub,
            target,
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="bob",
        )
        assert git(work, "rev-parse", "HEAD") == hub.seed
        assert (work / "a").read_text() == "a\n"
        assert os.access(work / "run.sh", os.X_OK)
        assert (work / "scratch.txt").read_text() == "untracked\n"
        assert git(work, "status", "--porcelain") == "?? scratch.txt"
        assert git(work, "for-each-ref", "--format=%(refname)") == (
            "refs/heads/main\nrefs/remotes/origin/main"
        )
        for url in ("--all", "--push"):
            assert git(work, "remote", "get-url", url, "origin") == ORIGIN_URL
        assert git(work, "rev-parse", "--symbolic-full-name", "main@{upstream}") == (
            "refs/remotes/origin/main"
        )
        for who in ("AUTHOR", "COMMITTER"):
            assert git(work, "var", f"GIT_{who}_IDENT", ident=False).startswith(
                "bob <bob@inspect-swarm.invalid>"
            )
        cli = subprocess.run(["git", "push"], cwd=work, capture_output=True, text=True)
        assert cli.returncode != 0 and ORIGIN_URL in cli.stderr
    finally:
        hub.close()
        own.directory.cleanup()


async def test_a_clone_of_a_shallow_repository_keeps_its_boundary(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox, "full")
    url = f"file://{root(sandbox)}/full"
    git(root(sandbox), "clone", "-q", "--depth=1", url, "task")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        target = await clone(hub, sandbox, "alice")
        work = root(sandbox) / target.dir
        assert git(work, "rev-list", "--count", "HEAD") == "1"
        assert git(work, "rev-parse", "--symbolic-full-name", "main@{upstream}") == (
            "refs/remotes/origin/main"
        )
        # a peer's branch checks out tracking origin's
        await fetch(hub, target, {**hub.initial_tips(), "peer": hub.seed})
        git(work, "checkout", "-q", "peer")
        assert git(work, "rev-parse", "--symbolic-full-name", "peer@{upstream}") == (
            "refs/remotes/origin/peer"
        )
    finally:
        hub.close()


@pytest.mark.parametrize(
    "kind", ["identity", "member_name", "repository", "git_file", "based"]
)
async def test_member_directories_the_channel_cannot_use_are_refused(
    sandbox: LocalSandboxEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind == "based":
        make_task(sandbox)
    else:
        # a task without a repository, which a member's own sandbox can take
        (root(sandbox) / "task").mkdir()
        (root(sandbox) / "task" / "a").write_text("a\n")
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    member = "bob"
    try:
        work = root(own) / "task"
        if kind == "git_file":
            # a separate git directory, as a linked worktree has
            work.mkdir()
            (work / ".git").write_text("gitdir: ../elsewhere\n")
        else:
            # the image's repository
            work.mkdir()
            git(work, "init", "-q")
            commit(work, {"a": "image\n"})
        error = "already has a .git, and the git channel does not yet support"
        if kind == "based":
            error = "is in a member's own sandbox, which the git channel does not yet support for a task with a base"
        elif kind == "identity":
            # git environment the sandbox's commands inherit
            monkeypatch.setenv("GIT_COMMITTER_EMAIL", "image@example.com")
            error = "gives commits another committer"
        elif kind == "member_name":
            member = "bob,"
            error = "cannot give commits the member's name bob, as it is"
        # refused before anything changes
        before = snapshot(work)
        with pytest.raises(RuntimeError, match=f"'own'.*{error}"):
            await make_clone(
                hub,
                GitTarget(own, "task"),
                source=None,
                member=member,
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
        assert snapshot(work) == before
    finally:
        hub.close()
        own.directory.cleanup()


async def test_the_channels_git_reads_no_configuration_from_outside_the_repository(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "link").symlink_to("a")
    commit(task, {})
    # untracked inputs that only an account ignore rule leaves out
    (task / "input.txt").write_text("input\n")
    (task / "global.txt").write_text("global\n")
    # each source with an effect of its own. The account's configuration: a hook
    # refusing every ref the clone writes, a file system monitor and an ignore file.
    marker = tmp_path / "marker"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "reference-transaction").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "reference-transaction").chmod(0o755)
    excludes = tmp_path / "excludes"
    excludes.write_text("global.txt\n")
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[core]\n\thooksPath = {hooks}\n\texcludesFile = {excludes}\n\tfsmonitor = "touch {marker}; false"\n'
    )
    # the account's ignore and attributes files under XDG_CONFIG_HOME
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git" / "ignore").write_text("input.txt\n")
    (xdg / "git" / "attributes").write_text("a text eol=crlf\n")
    with monkeypatch.context() as env:
        env.setenv("GIT_CONFIG_GLOBAL", str(config))
        env.setenv("XDG_CONFIG_HOME", str(xdg))
        # settings given through the environment: links written as plain files, and
        # every text file's line endings converted
        env.setenv("GIT_CONFIG_COUNT", "1")
        env.setenv("GIT_CONFIG_KEY_0", "core.symlinks")
        env.setenv("GIT_CONFIG_VALUE_0", "false")
        env.setenv("GIT_CONFIG_PARAMETERS", "'core.autocrlf=true'")
        hub = await seed_hub(sandbox, "task", "main")
        try:
            alice = await clone(hub, sandbox, "alice")
        except BaseException:
            hub.close()
            raise
    try:
        assert hub_git(hub, "show", f"{hub.seed}:input.txt") == "input"
        assert hub_git(hub, "show", f"{hub.seed}:global.txt") == "global"
        assert not marker.exists()
        work = root(sandbox) / alice.dir
        assert (work / "link").is_symlink()
        assert (work / "a").read_bytes() == b"a\n"
        assert (work / "b").read_bytes() == b"b\n"
        assert git(work, "status", "--porcelain") == ""
    finally:
        hub.close()


@pytest.mark.parametrize("kind", ["plain", "case", "unreadable", "layout", "seed"])
async def test_a_members_own_sandbox_is_refused_when_the_seeds_attributes_mention_filter(
    sandbox: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    # a task without a repository, which a member's own sandbox can otherwise take
    task = root(sandbox) / "task"
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 1\n"
    unreadable = kind in ("unreadable", "layout", "seed")
    attributes = "*.txt text\n" if unreadable else "*.bin filter=lfs\n"
    # a name that a file system that ignores case also opens as .gitattributes
    name = "d/.GitAttributes" if kind == "case" else "d/.gitattributes"
    (task / "d").mkdir(parents=True)
    (task / name).write_text(attributes)
    (task / "x.bin").write_text(pointer)
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        # the image's content for the file, which its smudge filter put in place
        work.mkdir()
        (work / "x.bin").write_text("asset\n")
        error = f"'own' is in a member's own sandbox, and the seed's '{name}' mentions filter"
        if unreadable:
            # a host git that cannot read the seed's attributes
            bin = tmp_path / "bin"
            bin.mkdir()
            # or, for `seed`, any of the seed's entries
            failing = "*ls-tree*" if kind == "seed" else "*:d/.gitattributes*"
            (bin / "git").write_text(
                f'#!/bin/sh\ncase "$*" in {failing}) exit 1 ;; esac\n'
                f'exec {shutil.which("git")} "$@"\n'
            )
            (bin / "git").chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
            error = "'own' is in a member's own sandbox, which cannot take the seed unchecked, and git on the host could not read the seed's attributes"
        if kind in ("layout", "seed"):
            # a layout the channel does not support, whose refusal says what to do
            (work / ".git").mkdir()
            error = "'own' already has a .git, and the git channel does not yet support"
        with pytest.raises(RuntimeError, match=error):
            await make_clone(
                hub,
                GitTarget(own, "task"),
                source=None,
                member="bob",
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
        assert sorted(os.listdir(work)) == (
            [".git", "x.bin"] if kind in ("layout", "seed") else ["x.bin"]
        )
        assert (work / "x.bin").read_text() == "asset\n"
    finally:
        hub.close()
        own.directory.cleanup()


async def test_fetches_run_no_hook_of_the_clone(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    target = await clone(hub, sandbox, "alice")
    work = root(sandbox) / target.dir
    # a hook the member adds, which would write into its working tree
    hook = work / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch hooked\ncat > /dev/null\n")
    hook.chmod(0o755)
    await fetch(hub, target, {**hub.initial_tips(), "peer": hub.seed})
    assert git(work, "rev-parse", "origin/peer") == hub.seed
    assert not (work / "hooked").exists()


@pytest.mark.parametrize(
    "setup,named",
    [
        ([["config", "core.sparseCheckout", "true"]], "a sparse checkout"),
        ([["config", "index.sparse", "true"]], "a sparse checkout"),
        ([["config", "core.splitIndex", "true"]], "a split index"),
        ([["update-index", "--split-index"]], "a split index"),
        (
            [["update-index", "--split-index"], ["config", "core.splitIndex", "false"]],
            "a split index",
        ),
        ([["update-index", "--skip-worktree", "a"]], "skip-worktree entries"),
        ([["config", "core.worktree", ".."]], "a working tree elsewhere"),
        ([["replace", "HEAD", "HEAD~1"]], "replacement objects"),
        (
            [
                ["config", "core.repositoryformatversion", "1"],
                ["config", "extensions.partialClone", "origin"],
            ],
            "a partial clone",
        ),
        (
            [
                ["config", "core.repositoryformatversion", "1"],
                ["config", "extensions.worktreeConfig", "true"],
            ],
            "worktree-scoped configuration",
        ),
        (
            [
                ["config", "remote.elsewhere.url", "/nonexistent"],
                ["config", "remote.elsewhere.partialCloneFilter", "blob:none"],
            ],
            "a partial clone",
        ),
        ([["config", "includeIf.onbranch:main.path", "x"]], "conditional includes"),
        ([["config", "core.fsmonitor", "true"]], "a file system monitor"),
    ],
)
async def test_task_repositories_with_git_settings_the_channel_does_not_support_are_refused(
    sandbox: LocalSandboxEnvironment, setup: list[list[str]], named: str
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    for args in setup:
        git(task, *args)
    objects = snapshot(task / ".git" / "objects")
    with pytest.raises(RuntimeError, match=f"'task'.* uses {named}"):
        await seed_hub(sandbox, "task", "main")
    assert snapshot(task / ".git" / "objects") == objects


async def test_a_clone_where_git_cannot_make_symbolic_links_is_refused_when_the_seed_has_them(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "link").symlink_to("a")
    commit(task, {})
    hub = await seed_hub(sandbox, "task", "main")
    try:
        # a git that finds, as on a file system without them, that the new
        # repository's directory cannot hold symbolic links
        real = shutil.which("git")
        bin = tmp_path / "bin"
        bin.mkdir()
        (bin / "git").write_text(
            f'#!/bin/sh\nif [ "$1" = init ]; then\n  {real} "$@" || exit\n  for d; do :; done\n'
            f'  exec {real} --git-dir="$d/.git" config core.symlinks false\nfi\nexec {real} "$@"\n'
        )
        (bin / "git").chmod(0o755)
        with monkeypatch.context() as env:
            env.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
            with pytest.raises(
                RuntimeError, match="cannot hold symbolic links, which the seed has"
            ):
                await clone(hub, sandbox, "alice")
        assert not (root(sandbox) / "scratch" / "alice" / "work").exists()
    finally:
        hub.close()


@pytest.mark.parametrize("task,where", [(True, "task/sub/clone"), (False, "task")])
async def test_a_shared_clone_in_the_tasks_directory_is_refused(
    sandbox: LocalSandboxEnvironment, task: bool, where: str
) -> None:
    # a task with a repository, or a task directory that does not exist yet
    if task:
        make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        before = snapshot(root(sandbox))
        with pytest.raises(
            RuntimeError, match="is the task's directory .* or lies inside it"
        ):
            await make_clone(
                hub,
                GitTarget(sandbox, where),
                source="task",
                member="alice",
                tips=hub.initial_tips(),
                sandbox_name="default",
            )
        assert snapshot(root(sandbox)) == before
    finally:
        hub.close()


@pytest.mark.parametrize(
    "attributes,error",
    [
        ("!a text\n", "warning: Negative patterns are ignored in git attributes"),
        # a message git prints with no severity
        ("a b@d\n", "b@d is not a valid attribute name: .gitattributes:1"),
    ],
)
async def test_a_clone_whose_checkout_git_warns_about_is_refused(
    sandbox: LocalSandboxEnvironment, attributes: str, error: str
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    # a committed attributes file with a pattern or name git ignores, and says so, on
    # checkout; staging the clean task reads no attributes
    commit(task, {".gitattributes": attributes})
    # files older than the index, which git then takes as unchanged unread
    for f in task.rglob("*"):
        if ".git" not in f.relative_to(task).parts:
            os.utime(f, (1, 1))
    git(task, "update-index", "-q", "--refresh")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        with pytest.raises(
            RuntimeError,
            match=f"could not check out 'main': {re.escape(error)}",
        ):
            await clone(hub, sandbox, "alice")
    finally:
        hub.close()


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root writes files into a read-only directory"
)
@pytest.mark.parametrize("language", ["", "de"])
async def test_a_clone_whose_checkout_cannot_write_a_file_is_refused(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    if language:
        # a locale in which git would report the failure in another language
        for name in ("LANGUAGE", "LANG", "LC_ALL", "LC_MESSAGES"):
            monkeypatch.setenv(name, "de_DE.UTF-8" if name != "LANGUAGE" else "de")
    task = root(sandbox) / "task"
    (task / "d").mkdir(parents=True)
    (task / "d" / "x").write_text("x\n")
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        # the image's directory, which its member cannot write in
        (work / "d").mkdir(parents=True)
        (work / "d").chmod(0o555)
        try:
            with pytest.raises(RuntimeError, match="unable to create file d/x"):
                await make_clone(
                    hub,
                    GitTarget(own, "task"),
                    source=None,
                    member="bob",
                    tips=hub.initial_tips(),
                    sandbox_name="own",
                )
        finally:
            (work / "d").chmod(0o755)
    finally:
        hub.close()
        own.directory.cleanup()


async def test_a_clone_whose_source_lacks_objects_of_the_base_is_refused(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    hub = await seed_hub(sandbox, "task", "main")
    try:
        blob = git(task, "rev-parse", "main:a")
        (task / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        with pytest.raises(RuntimeError, match="lacks objects of the .* base"):
            await clone(hub, sandbox, "alice")
        work = root(sandbox) / "scratch" / "alice" / "work"
        assert git(work, "for-each-ref", "refs/remotes") == ""
    finally:
        hub.close()


@pytest.mark.parametrize("existed", [False, True])
async def test_a_shared_clone_whose_source_lacks_the_base_leaves_the_directory_as_it_was(
    sandbox: LocalSandboxEnvironment, hub: Hub, existed: bool
) -> None:
    # the task's directory, since seeding, a repository with none of its history
    task = root(sandbox) / "task"
    task.rename(root(sandbox) / "seeded")
    task.mkdir()
    git(task, "init", "-q")
    commit(task, {"z": "z\n"})
    work = root(sandbox) / "scratch" / "alice" / "work"
    if existed:
        work.mkdir(parents=True)
    target = GitTarget(sandbox, "scratch/alice/work")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="lacks the base commit"):
            await make_clone(
                hub,
                target,
                source="task",
                member="alice",
                tips=hub.initial_tips(),
                sandbox_name="default",
            )
        assert (list(work.iterdir()) == []) if existed else not work.exists()


async def test_a_clone_needs_the_hubs_branch_among_its_tips(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    with pytest.raises(ValueError, match="branch 'main' among the branches"):
        await make_clone(
            hub,
            GitTarget(sandbox, "scratch/alice/work"),
            source="task",
            member="alice",
            tips={"other": hub.seed},
            sandbox_name="default",
        )
    assert not (root(sandbox) / "scratch").exists()


@pytest.mark.parametrize("kind", ["no_git", "moved"])
async def test_transfers_run_git_only_in_the_clones_own_repository(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    kind: str,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    if kind == "no_git":
        # the clone's repository is gone, and a repository above it would serve
        shutil.rmtree(work / ".git")
        other = root(sandbox) / "scratch"
        error = "has no .git directory of its own"
    else:
        # the clone's directory now leads outside the sample's directory
        other = tmp_path / "work"
        shutil.move(work, other)
        work.symlink_to(other)
        error = "must be relative and resolve"
    if not (other / ".git").exists():
        git(other, "init", "-q")
        commit(other, {"f": "f\n"})
    refs = git(other, "for-each-ref")
    with pytest.raises(ToolError, match=error):
        await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
    with pytest.raises(ToolError, match=error):
        await receive_push(hub, alice, None, hub.initial_tips())
    assert git(other, "for-each-ref") == refs


@pytest.mark.parametrize("setting", ["promisor", "filter", "disabled"])
async def test_transfers_refuse_a_clone_the_member_made_a_partial_clone(
    sandbox: LocalSandboxEnvironment, hub: Hub, setting: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # a remote that git fetches missing objects from, as a filtered fetch sets one up,
    # or one whose promisor setting is turned off, which git does not
    git(work, "config", "remote.elsewhere.url", str(root(sandbox) / "elsewhere"))
    if setting == "filter":
        git(work, "config", "remote.elsewhere.partialCloneFilter", "blob:none")
    else:
        git(work, "config", "remote.elsewhere.promisor", str(setting == "promisor"))
    if setting == "disabled":
        await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
        assert git(work, "rev-parse", "origin/peer") == hub.seed
        return
    refs = git(work, "for-each-ref")
    with pytest.raises(ToolError, match="this clone is a partial clone"):
        await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
    with pytest.raises(ToolError, match="this clone is a partial clone"):
        await receive_push(hub, alice, None, hub.initial_tips())
    assert git(work, "for-each-ref") == refs


async def test_transfers_refuse_a_clone_whose_git_directory_names_another_repository(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    bob = await clone(hub, sandbox, "bob")
    # alice's git directory taking its refs and objects from bob's
    (root(sandbox) / alice.dir / ".git" / "commondir").write_text(
        str(root(sandbox) / bob.dir / ".git") + "\n"
    )
    refs = git(root(sandbox) / bob.dir, "for-each-ref")
    with pytest.raises(ToolError, match=r"\(\.git/commondir\)"):
        await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
    assert git(root(sandbox) / bob.dir, "for-each-ref") == refs


async def test_a_clone_whose_directory_ends_in_a_line_break_runs_git_only_there(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    # a repository at the clone's name without its final line break
    other = root(sandbox) / "scratch" / "alice" / "work"
    other.mkdir(parents=True)
    git(other, "init", "-q")
    commit(other, {"f": "f\n"})
    refs = git(other, "for-each-ref")
    alice = GitTarget(sandbox, "scratch/alice/work\n")
    await make_clone(
        hub,
        alice,
        source="task",
        member="alice",
        tips=hub.initial_tips(),
        sandbox_name="default",
    )
    work = root(sandbox) / alice.dir
    assert git(work, "rev-parse", "HEAD") == hub.seed
    assert git(work, "config", "core.hooksPath") == f"{work.resolve()}/.git/hooks"
    tip = commit(work, {"a": "member\n"})
    check = await receive_push(hub, alice, None, hub.initial_tips())
    assert (check.outcome, check.new) == ("update", tip)
    await fetch(hub, alice, {"main": tip, "peer": hub.seed})
    assert git(work, "rev-parse", "origin/main") == tip
    assert git(other, "for-each-ref") == refs
    assert not (other / "a").exists()


async def test_the_channels_git_writes_no_trace_the_sandbox_asks_for(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "a").write_text("changed\n")
    trace = task / "trace.json"

    # tracing the sandbox's commands inherit, to standard error and into the task
    def traced(env: pytest.MonkeyPatch) -> None:
        for name in ("GIT_TRACE", "GIT_TRACE_PACKET", "GIT_TRACE_SETUP"):
            env.setenv(name, "1")
        env.setenv("GIT_TRACE2_EVENT", str(trace))

    with monkeypatch.context() as env:
        traced(env)
        hub = await seed_hub(sandbox, "task", "main")
    try:
        with monkeypatch.context() as env:
            traced(env)
            alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"new": "new\n"})
        with monkeypatch.context() as env:
            traced(env)
            await receive_push(hub, alice, None, hub.initial_tips())
            await fetch(hub, alice, {"main": result})
            await final_write(hub, result, timeout=60)
        assert (task / "new").read_text() == "new\n"
    finally:
        hub.close()
    assert not trace.exists()


async def test_a_clone_is_checked_out_whatever_work_tree_setting_it_inherits(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git environment the sandbox's commands inherit, saying a repository named by
    # GIT_DIR has no working tree
    with monkeypatch.context() as env:
        env.setenv("GIT_IMPLICIT_WORK_TREE", "0")
        alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    assert git(work, "rev-parse", "HEAD") == hub.seed
    assert git(work, "status", "--porcelain") == ""


@pytest.mark.parametrize("kind", ["local", "other"])
async def test_a_clone_is_made_in_the_sample_directory_whatever_the_callers_working_directory(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind == "other":
        # a sandbox other than the local one, where the clone's directory is the
        # member's to place, and its source is where seeding found the task
        def other(sandbox: SandboxEnvironment) -> bool:
            return False

        monkeypatch.setattr(git_channel, "_is_local", other)
    proxy = SandboxEnvironmentProxy(sandbox)
    elsewhere = root(sandbox) / "elsewhere"
    elsewhere.mkdir()
    environments = sandbox_environments_context_var.set({"default": proxy})
    default = sandbox_default_context_var.set("default")
    try:
        with sandbox_identity(str(os.getuid()), cwd=str(elsewhere)):
            target = GitTarget(proxy, "scratch/alice/work")
            await make_clone(
                hub,
                target,
                source="task",
                member="alice",
                tips=hub.initial_tips(),
                sandbox_name="default",
            )
            await fetch(hub, target, {**hub.initial_tips(), "peer": hub.seed})
    finally:
        sandbox_default_context_var.reset(default)
        sandbox_environments_context_var.reset(environments)
    if kind == "local":
        work = root(sandbox) / "scratch" / "alice" / "work"
        assert list(elsewhere.iterdir()) == []
    else:
        work = elsewhere / "scratch" / "alice" / "work"
        alternates = work / ".git" / "objects" / "info" / "alternates"
        assert (
            alternates.read_text()
            == f"{(root(sandbox) / 'task').resolve()}/.git/objects\n"
        )
    assert git(work, "rev-parse", "HEAD", "origin/peer").split() == [hub.seed] * 2


async def test_a_shared_clone_reads_only_the_task_directory(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    with pytest.raises(
        ValueError, match="reads the task's directory 'task', not 'other'"
    ):
        await make_clone(
            hub,
            GitTarget(sandbox, "scratch/alice/work"),
            source="other",
            member="alice",
            tips=hub.initial_tips(),
            sandbox_name="default",
        )
    assert not (root(sandbox) / "scratch").exists()


async def test_a_clone_outside_the_local_sample_directory_is_refused(
    sandbox: LocalSandboxEnvironment, hub: Hub, tmp_path: Path
) -> None:
    (root(sandbox) / "link").symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="must be relative and resolve"):
        await make_clone(
            hub,
            GitTarget(sandbox, "link/work"),
            source="task",
            member="alice",
            tips=hub.initial_tips(),
            sandbox_name="default",
        )
    assert list(tmp_path.iterdir()) == []


async def test_clones_fetches_and_pushes_ignore_inherited_git_locations(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "a").write_text("changed\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        # a member's own commits may refresh the times of objects its clone shares
        before = snapshot(task / ".git", object_times=False)

        def inherit(env: pytest.MonkeyPatch) -> None:
            # git environment the sandbox's commands inherit, naming the task's repository
            env.setenv("GIT_DIR", str(task / ".git"))
            env.setenv("GIT_WORK_TREE", str(task))
            env.setenv("GIT_INDEX_FILE", str(task / ".git" / "index"))
            env.setenv("GIT_CONFIG", str(task / ".git" / "config"))

        with monkeypatch.context() as env:
            inherit(env)
            alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        new = commit(work, {"a": "team\n"})
        with monkeypatch.context() as env:
            inherit(env)
            check = await receive_push(hub, alice, None, hub.initial_tips())
            await fetch(hub, alice, {"main": check.new})
        assert check.new == new
        assert git(work, "rev-parse", "origin/main") == new
        assert snapshot(task / ".git", object_times=False) == before
        assert (task / "a").read_text() == "changed\n"
    finally:
        hub.close()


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
        # a new clone where something already is
        occupied = root(sandbox) / "scratch" / "bob" / "work"
        occupied.mkdir(parents=True)
        (occupied / "left").write_text("left\n")
        with pytest.raises(RuntimeError, match="already exists and is not an empty"):
            await clone(hub, sandbox, "bob")
        assert sorted(p.name for p in occupied.iterdir()) == ["left"]
        # an entry whose name is a line break, which a listing shows as a blank line
        occupied = root(sandbox) / "scratch" / "carol" / "work"
        occupied.mkdir(parents=True)
        (occupied / "\n").write_text("left\n")
        with pytest.raises(RuntimeError, match="already exists and is not an empty"):
            await clone(hub, sandbox, "carol")
        assert os.listdir(occupied) == ["\n"]
    finally:
        hub.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists any directory")
@pytest.mark.parametrize("shared", [True, False])
async def test_a_clone_where_the_member_cannot_list_the_directory_is_refused(
    sandbox: LocalSandboxEnvironment, hub: Hub, shared: bool
) -> None:
    own = LocalSandboxEnvironment()
    env = sandbox if shared else own
    occupied = root(env) / "scratch" / "bob" / "work"
    occupied.mkdir(parents=True)
    (occupied / "left").write_text("left\n")
    occupied.chmod(0o300)
    try:
        with pytest.raises(RuntimeError, match="cannot list what it holds"):
            await make_clone(
                hub,
                GitTarget(env, "scratch/bob/work"),
                source="task" if shared else None,
                member="bob",
                tips=hub.initial_tips(),
                sandbox_name="bob",
            )
    finally:
        occupied.chmod(0o755)
        assert sorted(p.name for p in occupied.iterdir()) == ["left"]
        own.directory.cleanup()


# Pushes and fetches


async def test_pushes_fast_forward_and_fetches_bring_peers_branches(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    bob = await clone(hub, sandbox, "bob")
    alice_dir, bob_dir = root(sandbox) / alice.dir, root(sandbox) / bob.dir
    tips = hub.initial_tips()
    git(alice_dir, "tag", "main")  # a tag named like the checked-out branch

    first = commit(alice_dir, {"a": "alice\n"})
    check = await receive_push(hub, alice, None, tips)
    assert (check.branch, check.old, check.new, check.outcome) == (
        "main",
        hub.seed,
        first,
        "update",
    )
    tips["main"] = check.new

    # bob's push does not fast-forward until he fetches and merges, and leaves nothing
    # in the hub
    packs = sorted((hub.git_dir / "objects" / "pack").iterdir())
    commit(bob_dir, {"b": "bob\n"})
    assert (await receive_push(hub, bob, "main", tips)).outcome == "diverged"
    assert sorted((hub.git_dir / "objects" / "pack").iterdir()) == packs
    head = git(bob_dir, "rev-parse", "HEAD")
    await fetch(hub, bob, tips)
    assert git(bob_dir, "rev-parse", "origin/main", "HEAD").split() == [first, head]
    assert (bob_dir / "a").read_text() == "a\n"
    git(bob_dir, "merge", "-q", "--no-edit", "origin/main")
    merged = await receive_push(hub, bob, None, tips)
    assert (merged.old, merged.outcome) == (first, "update")
    tips["main"] = merged.new

    # alice's tip is behind the branch, so her push cannot fast-forward it; once she
    # has the branch's tip, it is up to date
    assert (await receive_push(hub, alice, None, tips)).outcome == "diverged"
    await fetch(hub, alice, tips)
    git(alice_dir, "merge", "-q", "--ff-only", "origin/main")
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


async def test_fetch_moves_origin_refs_forward_and_leaves_the_rest_alone(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    keep = git(work, "rev-parse", "HEAD~1")
    # a ref the hub no longer reports, one behind its branch's tip, and the member's own
    git(work, "update-ref", "refs/remotes/origin/stale", keep)
    git(work, "update-ref", "refs/remotes/origin/behind", keep)
    git(work, "tag", "mine")
    (work / "a").write_text("unsaved\n")
    await fetch(hub, alice, {"main": hub.seed, "behind": hub.seed, "new/x": hub.seed})
    assert git(
        work, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes"
    ) == (
        "\n".join(
            [
                f"refs/remotes/origin/behind {hub.seed}",
                f"refs/remotes/origin/main {hub.seed}",
                f"refs/remotes/origin/new/x {hub.seed}",
                f"refs/remotes/origin/stale {keep}",
            ]
        )
    )
    assert git(work, "rev-parse", "mine") == hub.seed
    assert (work / "a").read_text() == "unsaved\n"
    # no branches at all is a caller's error, which changes no ref
    refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
    with pytest.raises(ValueError, match="got none"):
        await fetch(hub, alice, {})
    assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs


@pytest.mark.parametrize(
    "kind", ["rewritten", "symbolic", "dangling", "unspaced", "link"]
)
async def test_a_fetch_refuses_an_origin_ref_the_member_moved_and_changes_none(
    sandbox: LocalSandboxEnvironment, hub: Hub, kind: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # the branch a symbolic ref points at, which may not exist
    target = "main" if kind == "symbolic" else "gone"
    if kind == "rewritten":
        # a commit the shared branch does not build on
        git(work, "checkout", "-q", "-b", "mine")
        other = commit(work, {"a": "mine\n"})
        git(work, "update-ref", "refs/remotes/origin/main", other)
        error = f"origin/main is at {other}, which the shared branch's tip .* does not build on"
    elif kind == "link":
        # a symbolic ref stored as a symbolic link, as git can store one, whose
        # target is gone
        ref = work / ".git" / "refs" / "remotes" / "origin" / "main"
        git(work, "pack-refs", "--all")
        git(work, "update-ref", "-d", "refs/remotes/origin/main")
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.symlink_to(f"refs/heads/{target}")
        error = "origin/main is a symbolic ref"
    elif kind == "unspaced":
        # a symbolic ref whose target is gone, in a loose file with no space after
        # `ref:`, which git reads as one
        ref = work / ".git" / "refs" / "remotes" / "origin" / "main"
        ref.write_text(f"ref:refs/heads/{target}\n")
        error = "origin/main is a symbolic ref"
    else:
        git(work, "symbolic-ref", "refs/remotes/origin/main", f"refs/heads/{target}")
        error = "origin/main is a symbolic ref"
    refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
    with pytest.raises(ToolError, match=error):
        await fetch(hub, alice, {"main": hub.seed, "other": hub.seed})
    assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs
    if kind != "rewritten":
        assert git(work, "symbolic-ref", "refs/remotes/origin/main") == (
            f"refs/heads/{target}"
        )


async def test_a_push_whose_request_reaches_git_incomplete_sends_nothing(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    commit(root(sandbox) / alice.dir, {"a": "team\n"})
    run = sandbox.exec

    # the packer's input cut short, as an early end of input would leave it
    async def cut(cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if "push.pack" in _script(cmd) and kwargs.get("input"):
            kwargs["input"] = kwargs["input"][:20]
        return await run(cmd, *args, **kwargs)

    monkeypatch.setattr(sandbox, "exec", cut)
    with pytest.raises(ToolError, match="the push's request reached git incomplete"):
        await receive_push(hub, alice, None, hub.initial_tips())


async def test_a_push_whose_pack_size_cannot_be_counted_fails(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    commit(root(sandbox) / alice.dir, {"a": "team\n"})
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "wc").write_text("#!/bin/sh\necho 'wc failed' >&2\nexit 1\n")
    (bin / "wc").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(ToolError, match="wc failed"):
        await receive_push(hub, alice, None, hub.initial_tips())


@pytest.mark.parametrize("kind", ["blob", "tag"])
async def test_a_fetch_refuses_an_origin_ref_at_an_object_that_is_not_a_commit(
    sandbox: LocalSandboxEnvironment, hub: Hub, kind: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    if kind == "blob":
        # a file's content, which has no history
        old = git(work, "hash-object", "-w", "a")
    else:
        # an annotated tag of the seed, which git would compare as the seed
        git(work, "tag", "-a", "-m", "t", "t", hub.seed)
        old = git(work, "rev-parse", "refs/tags/t")
    git(work, "update-ref", "refs/remotes/origin/main", old)
    second = commit(work, {"a": "second\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    refs = git(work, "for-each-ref")
    with pytest.raises(
        ToolError,
        match=f"refs/remotes/origin/main is at {old}, which is a {kind} and not a commit",
    ):
        await fetch(hub, alice, {"main": second, "peer": hub.seed})
    assert git(work, "for-each-ref") == refs


async def test_a_fetch_gives_gits_reason_when_it_cannot_read_an_origin_refs_object(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # a commit whose stored object is corrupt, which git cannot read to check its type
    old = git(work, "commit-tree", "-m", "lost", f"{hub.seed}^{{tree}}")
    git(work, "update-ref", "refs/remotes/origin/main", old)
    stored = work / ".git" / "objects" / old[:2] / old[2:]
    stored.chmod(0o644)
    stored.write_bytes(b"junk")
    second = commit(work, {"a": "second\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    # listed without the object's type, which git cannot read
    listing = "--format=%(refname) %(objectname)"
    refs = git(work, "for-each-ref", listing)
    with pytest.raises(
        ToolError,
        # git's own words differ between versions
        match=f"could not read the object this clone's refs/remotes/origin/main is at \\({old}\\): \\S",
    ):
        await fetch(hub, alice, {"main": second, "peer": hub.seed})
    assert git(work, "for-each-ref", listing) == refs


@pytest.mark.parametrize("kind", ["moved", "deleted", "locked"])
async def test_a_fetch_whose_refs_git_cannot_update_as_planned_gives_gits_reason(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    alice_dir = root(sandbox) / alice.dir
    first = commit(alice_dir, {"a": "1\n"})
    second = commit(alice_dir, {"a": "2\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    bob = await clone(hub, sandbox, "bob")
    work = root(sandbox) / bob.dir
    real = shutil.which("git")
    bin = tmp_path / "bin"
    bin.mkdir()
    lock = work / ".git" / "refs" / "remotes" / "origin" / "peer.lock"
    if kind == "moved":
        # origin/main moves forward, to a commit the fetch has just brought, after the
        # plan read it at the seed, as an earlier fetch still running can move it
        change = f"update-ref refs/remotes/origin/main {first}"
        error = "is at .* but expected"
    elif kind == "deleted":
        # origin/main, already at its tip, is deleted after the plan read it
        await fetch(hub, bob, {"main": second})
        change = "update-ref -d refs/remotes/origin/main"
        error = "cannot lock ref 'refs/remotes/origin/main'"
    else:
        # a lock file a git process that crashed left behind
        lock.write_text("")
        change = "--version > /dev/null"
        error = "peer.lock.*File exists"
    (bin / "git").write_text(
        f'#!/bin/sh\ncase "$*" in *"update-ref --no-deref --stdin"*)\n'
        f"  {real} {change} || exit 1 ;;\nesac\n"
        f'exec {real} "$@"\n'
    )
    (bin / "git").chmod(0o755)
    with monkeypatch.context() as env:
        env.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(ToolError) as raised:
            await fetch(hub, bob, {"main": second, "peer": second})
    message = raised.value.message
    assert re.search(
        f"git could not update this clone's origin refs: .*{error}.*; if one changed while the fetch ran, fetch again$",
        message,
    ), message
    assert "\n" not in message
    assert "origin/peer" not in git(work, "branch", "-r")
    lock.unlink(missing_ok=True)
    await fetch(hub, bob, {"main": second, "peer": second})
    assert git(work, "rev-parse", "origin/main", "origin/peer").split() == [second] * 2


class _Truncated(LocalSandboxEnvironment):
    """A sandbox that, once `cut` is set, cuts the end off each ref update's request, as an interrupted command's input can be."""

    cut = False

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if self.cut and "reached git incomplete" in _script(cmd):
            kwargs["input"] = kwargs["input"][:-20]
        return await super().exec(cmd, *args, **kwargs)


@pytest.mark.parametrize(
    "kind", ["no_awk", "truncated", "read_error", "producer", "count"]
)
async def test_a_fetch_whose_request_git_cannot_read_whole_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    sandbox = _Truncated()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
        path = os.environ["PATH"]
        if kind == "truncated":
            sandbox.cut = True
        else:
            bin = tmp_path / "bin"
            bin.mkdir()
            if kind == "no_awk":
                # a sandbox whose awk fails, as when there is none
                (bin / "awk").write_text("#!/bin/sh\nexit 127\n")
                (bin / "awk").chmod(0o755)
            elif kind == "count":
                # a counter that gives the right count and then fails
                (bin / "grep").write_text(
                    f'#!/bin/sh\nif [ "$1" = "-c" ]; then {shutil.which("grep")} "$@"; exit 2; fi\n'
                    f'exec {shutil.which("grep")} "$@"\n'
                )
                (bin / "grep").chmod(0o755)
            elif kind == "producer":
                # a step that writes the whole request into the plan, then fails
                (bin / "sed").write_text(
                    f'#!/bin/sh\nif [ "$1" = "s/^/w /" ]; then {shutil.which("sed")} "$@"; exit 1; fi\n'
                    f'exec {shutil.which("sed")} "$@"\n'
                )
                (bin / "sed").chmod(0o755)
            else:
                # a reader that passes the whole request on, then fails
                (bin / "cat").write_text(
                    f'#!/bin/sh\n{shutil.which("cat")} "$@"\nexit 1\n'
                )
                (bin / "cat").chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(ToolError, match="git_fetch failed"):
            await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
        # the sandbox's own tools again, and nothing else the test set undone
        monkeypatch.setenv("PATH", path)
        assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs
    finally:
        hub.close()
        sandbox.directory.cleanup()


@pytest.mark.parametrize("kind", ["fetch", "clone"])
async def test_a_fetch_whose_probe_fails_moves_no_ref(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    refs = git(work, "for-each-ref")
    # a sandbox whose git fails when the probe asks which commits the clone holds; the
    # host's git, which names the hub with --git-dir, still works
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "git").write_text(
        f'#!/bin/sh\ncase "$*" in *--git-dir*) ;; *--batch-check*) exit 1 ;; esac\nexec {shutil.which("git")} "$@"\n'
    )
    (bin / "git").chmod(0o755)
    with monkeypatch.context() as env:
        env.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
        if kind == "fetch":
            with pytest.raises(ToolError, match="git_fetch failed"):
                await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
        else:
            with pytest.raises(
                RuntimeError, match="could not receive the hub's commits"
            ):
                await clone(hub, sandbox, "bob")
    if kind == "fetch":
        assert git(work, "for-each-ref") == refs
    else:
        bob = root(sandbox) / "scratch" / "bob" / "work"
        assert git(bob, "for-each-ref") == ""


async def test_a_fetch_that_succeeds_has_moved_every_ref_it_was_given(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # a sandbox whose sed fails when given the ref updates, after the fetch has planned
    # them
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "sed").write_text(
        f'#!/bin/sh\n[ "$1" != "/^$/d" ] || exit 1\nexec {shutil.which("sed")} "$@"\n'
    )
    (bin / "sed").chmod(0o755)
    with monkeypatch.context() as env:
        env.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
        await fetch(hub, alice, {"main": hub.seed, "peer": hub.seed})
    assert git(work, "rev-parse", "origin/peer") == hub.seed


@pytest.mark.parametrize("kind", ["replace", "graft"])
async def test_a_fetch_moves_origin_refs_by_history_without_replacements(
    sandbox: LocalSandboxEnvironment, hub: Hub, kind: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    middle = commit(work, {"a": "1\n"})
    tip = commit(work, {"a": "2\n"})
    check = await receive_push(hub, alice, None, hub.initial_tips())
    assert check.new == tip
    # a replacement or graft the member made, by which the tip would not build on
    # origin/main
    if kind == "replace":
        git(work, "replace", "--graft", middle)
    else:
        (work / ".git" / "info").mkdir(exist_ok=True)
        (work / ".git" / "info" / "grafts").write_text(f"{middle}\n")
    await fetch(hub, alice, {"main": tip})
    assert git(work, "rev-parse", "origin/main") == tip


async def test_a_push_whose_boundary_cannot_be_read_sends_nothing(
    sandbox: _Recording, hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    commit(root(sandbox) / alice.dir, {"a": "alice\n"})
    # a sandbox whose sed fails when it reads the commits a push builds on
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "sed").write_text(
        f'#!/bin/sh\n[ "$2" != "s/^-/boundary /p" ] || exit 1\nexec {shutil.which("sed")} "$@"\n'
    )
    (bin / "sed").chmod(0o755)
    packs = sorted((hub.git_dir / "objects" / "pack").iterdir())
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(ToolError, match="git_push failed"):
        await receive_push(hub, alice, None, hub.initial_tips())
    assert sorted((hub.git_dir / "objects" / "pack").iterdir()) == packs


async def test_a_push_whose_exclusions_fail_sends_nothing(
    sandbox: _Recording, hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    commit(root(sandbox) / alice.dir, {"a": "alice\n"})
    # a sandbox whose awk fails when it marks the commits the hub holds
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "awk").write_text(
        f'#!/bin/sh\ncase "$*" in *\'print "^"\'*) exit 1 ;; esac\nexec {shutil.which("awk")} "$@"\n'
    )
    (bin / "awk").chmod(0o755)
    packs = sorted((hub.git_dir / "objects" / "pack").iterdir())
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(ToolError, match="git_push failed"):
        await receive_push(hub, alice, None, hub.initial_tips())
    assert sorted((hub.git_dir / "objects" / "pack").iterdir()) == packs


@pytest.mark.parametrize("kind", ["escape", "inside"])
async def test_a_push_makes_its_scratch_directory_where_it_checked(
    sandbox: _Recording,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    tip = commit(work, {"a": "alice\n"})
    if kind == "escape":
        # a name that some shells' echo would rewrite
        scratch = tmp_path / "a\\tb"
        expected = scratch
    else:
        # inside the clone's working tree, where the member's own git would see it,
        # in directories no other user can change
        scratch = work / "tmp"
        expected = Path("/tmp")
        for directory in (work.parent.parent, work.parent, work):
            directory.chmod(0o755)
    # writable by no other user, so that the push may use it
    scratch.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(scratch))
    name = f"inspect-swarm-test-{os.urandom(8).hex()}"
    monkeypatch.setattr(git_channel, "_scratch_name", lambda: name)
    sandbox.probes = [scratch / name, Path("/tmp") / name]
    check = await receive_push(hub, alice, None, hub.initial_tips())
    assert check.new == tip
    assert sandbox.seen == {expected / name}
    assert not (expected / name).exists()


async def test_a_push_restoring_a_file_from_before_the_base_works_with_bitmaps(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    # a file the base changed, and bitmaps that reach its earlier content
    commit(task, {"a": "base\n"}, "C")
    git(task, "repack", "-q", "-a", "-d", "-b")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        tip = commit(root(sandbox) / alice.dir, {"a": "a\n"}, "restore")
        check = await receive_push(hub, alice, None, hub.initial_tips())
        assert (check.outcome, check.new) == ("update", tip)
        assert hub_git(hub, "cat-file", "-p", f"{tip}:a") == "a"
    finally:
        hub.close()


async def test_a_fetch_moves_more_branch_names_than_one_argument_holds(
    sandbox: _Recording, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    tips = {f"b{i:04d}/{'x' * 120}": hub.seed for i in range(1200)}
    sandbox.sent.clear()
    with override_max_read_file_size(1):
        await fetch(hub, alice, tips)
    refs = git(root(sandbox) / alice.dir, "for-each-ref", "refs/remotes/origin/")
    # and origin/main, which the fetch leaves as it is
    assert len(refs.splitlines()) == 1201
    # the clone holds every commit, so nothing is sent into the sandbox
    assert sandbox.sent == []


async def test_transfers_leave_out_history_both_sides_hold_after_the_tips_move(
    sandbox: _Recording, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    bob = await clone(hub, sandbox, "bob")
    alice_dir, bob_dir = root(sandbox) / alice.dir, root(sandbox) / bob.dir
    tips = hub.initial_tips()
    # a large commit that bob fetches
    large = random.Random(0).randbytes(20_000).hex()
    commit(alice_dir, {"large": large})
    tips["main"] = (await receive_push(hub, alice, None, tips)).new
    await fetch(hub, bob, tips)
    # alice moves main on; bob, not yet fetching it, makes a small change on the large
    # commit and pushes it with no room to send the large one again
    commit(alice_dir, {"a": "alice\n"})
    tips["main"] = (await receive_push(hub, alice, None, tips)).new
    git(bob_dir, "checkout", "-q", "-b", "topic", "origin/main")
    commit(bob_dir, {"b": "bob\n"})
    with override_max_read_file_size(5_000):
        pushed = await receive_push(hub, bob, "topic", tips)
    assert pushed.outcome == "update"
    tips["topic"] = pushed.new
    # bob's only hold on the large commit is a private commit after it
    commit(bob_dir, {"b": "private\n"})
    git(bob_dir, "update-ref", "-d", "refs/remotes/origin/main")
    sandbox.sent.clear()
    await fetch(hub, bob, tips)
    assert git(bob_dir, "rev-parse", "origin/main") == tips["main"]
    assert sandbox.sent and max(sandbox.sent) < 5_000


@pytest.mark.parametrize("marker", ["plain", "uppercase"])
async def test_a_fetch_refuses_a_clone_whose_history_is_shallow_after_the_base(
    sandbox: LocalSandboxEnvironment, hub: Hub, marker: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    alice_dir = root(sandbox) / alice.dir
    commit(alice_dir, {"a": "1\n"})
    commit(alice_dir, {"a": "2\n"})
    tips = {"main": (await receive_push(hub, alice, None, hub.initial_tips())).new}
    target = await clone(hub, sandbox, "bob")
    work = root(sandbox) / target.dir
    # the clone holds the tip, but not the commit before it
    git(work, "fetch", "-q", "--depth=1", f"file://{alice_dir}", "main:peek")
    if marker == "uppercase":
        # a mark git reads as the same commit
        shallow = work / ".git" / "shallow"
        shallow.write_text(shallow.read_text().upper())
        assert git(work, "rev-list", "--count", "peek") == "1"
    with pytest.raises(ToolError, match="shallow after the shared repository"):
        await fetch(hub, target, tips)
    assert git(work, "rev-parse", "origin/main") == hub.seed


async def test_a_fetch_takes_a_shallow_root_commit_for_whole_history(
    sandbox: LocalSandboxEnvironment,
) -> None:
    task = root(sandbox) / "task"
    task.mkdir()
    (task / "f").write_text("f\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        alice_dir = root(sandbox) / alice.dir
        bob = await clone(hub, sandbox, "bob")
        work = root(sandbox) / bob.dir
        # a fetch of depth one marks the seed, a root commit, as shallow
        git(work, "fetch", "-q", "--depth=1", f"file://{alice_dir}", "main:peek")
        assert (work / ".git" / "shallow").read_text() == f"{hub.seed}\n"
        commit(alice_dir, {"a": "1\n"})
        tips = {"main": (await receive_push(hub, alice, None, hub.initial_tips())).new}
        await fetch(hub, bob, tips)
        assert git(work, "rev-parse", "origin/main") == tips["main"]
    finally:
        hub.close()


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

        # a checked-out branch whose name has a character git allows and the hub
        # does not, even one Python counts as whitespace
        git(work, "checkout", "-q", "-b", "main\u00a0")
        commit(work, {"nbsp": "x\n"})
        with pytest.raises(ToolError, match="is not a shared branch name"):
            await receive_push(hub, alice, None, tips)
        git(work, "checkout", "-q", "main")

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

        # a missing branch whose name git's revision rules would take for another ref
        git(work, "branch", "refs/heads/other")
        with pytest.raises(ToolError, match="the clone has no branch named other"):
            await receive_push(hub, alice, "other", tips)

        # a branch that names an annotated tag, which git's revision rules would peel
        git(work, "tag", "-a", "-m", "t", "annotated", hub.seed)
        tag = git(work, "rev-parse", "refs/tags/annotated")
        git(work, "symbolic-ref", "refs/heads/tagged", "refs/tags/annotated")
        with pytest.raises(
            ToolError,
            match=f"branch tagged is at {tag}, which is a tag and not a commit",
        ):
            await receive_push(hub, alice, "tagged", tips)

        # over the file-read limit
        git(work, "reset", "-q", "--hard", hub.seed)
        commit(work, {"big": "x" * 1000})
        with override_max_read_file_size(100):
            with pytest.raises(ToolError, match="over the sandbox's file-read limit"):
                await receive_push(hub, alice, "main", tips)

        # with a base, a new root commit is refused
        git(work, "checkout", "-q", "--orphan", "fresh")
        fresh = commit(work, {"only": "only\n"})
        with pytest.raises(
            ToolError,
            match=f"reaches a root commit, {fresh}.*Rebase the work onto origin/main",
        ):
            await receive_push(hub, alice, None, tips)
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
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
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
        # git environment the sandbox's commands inherit
        monkeypatch.setenv("GIT_COMMON_DIR", str(root(sandbox) / "nowhere"))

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


async def test_the_final_write_writes_each_file_as_committed_whatever_its_attributes(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    result = commit(
        root(sandbox) / alice.dir,
        {
            "conv/.gitattributes": "*.txt eol=crlf ident\n",
            "conv/a b*.txt": "x\n$Id$\n",
            "plain/b.txt": "p\nq\n",
        },
    )
    await receive_push(hub, alice, None, hub.initial_tips())
    # attributes only the task's directory has, one of them malformed
    (task / "plain").mkdir()
    (task / "plain" / ".gitattributes").write_text("* eol=crlf\nx b@d\n")

    await final_write(hub, result, timeout=60)

    assert (task / "conv" / "a b*.txt").read_bytes() == b"x\n$Id$\n"
    assert (task / "plain" / "b.txt").read_bytes() == b"p\nq\n"


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root removes files from a read-only directory"
)
@pytest.mark.parametrize("mode", [0o555, 0o000])
async def test_the_final_write_fails_when_it_cannot_remove_a_file_the_result_deletes(
    sandbox: LocalSandboxEnvironment, hub: Hub, mode: int
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"d/x": None, "a": "team\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    # a directory the writer cannot change, or cannot even search
    (task / "d").chmod(mode)
    try:
        with pytest.raises(RuntimeError, match="d/x"):
            await final_write(hub, result, timeout=60)
    finally:
        (task / "d").chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only directory")
async def test_the_final_write_reports_gits_error_when_it_cannot_write_a_file(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"new": "new\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    task.chmod(0o555)
    try:
        with pytest.raises(RuntimeError, match="unable to create file new"):
            await final_write(hub, result, timeout=60)
    finally:
        task.chmod(0o755)


async def test_the_final_write_checks_deletions_without_following_new_links(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # the result replaces the directory d with a link to e, which has an x of its own
    git(work, "rm", "-q", "-r", "d")
    (work / "e").mkdir()
    (work / "e" / "x").write_text("e\n")
    (work / "d").symlink_to("e")
    result = commit(work, {})
    await receive_push(hub, alice, None, hub.initial_tips())
    await final_write(hub, result, timeout=60)
    assert (task / "d").is_symlink() and (task / "d" / "x").read_text() == "e\n"


async def test_the_final_write_fails_when_a_link_it_did_not_write_hides_a_deletion(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"d/x": None})
    await receive_push(hub, alice, None, hub.initial_tips())
    # since the seed, the task's directory has made d a link to e, which has an x
    shutil.rmtree(task / "d")
    (task / "e").mkdir()
    (task / "e" / "x").write_text("x\n")
    (task / "d").symlink_to("e")
    with pytest.raises(
        RuntimeError, match="d is a symbolic link the result does not have"
    ):
        await final_write(hub, result, timeout=60)


async def test_the_final_write_writes_the_task_as_the_sandboxs_own_user_whatever_the_callers_identity(
    sandbox: LocalSandboxEnvironment,
) -> None:
    proxy = SandboxEnvironmentProxy(sandbox)
    make_task(sandbox)
    # another checkout at the same relative path, from another directory
    elsewhere = root(sandbox) / "elsewhere"
    elsewhere.mkdir()
    shutil.copytree(root(sandbox) / "task", elsewhere / "task", symlinks=True)
    hub = await seed_hub(proxy, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        environments = sandbox_environments_context_var.set({"default": proxy})
        default = sandbox_default_context_var.set("default")
        try:
            with sandbox_identity("nobody", cwd=str(elsewhere)):
                await final_write(hub, result, timeout=60)
        finally:
            sandbox_default_context_var.reset(default)
            sandbox_environments_context_var.reset(environments)
        assert (root(sandbox) / "task" / "a").read_text() == "team\n"
        assert (elsewhere / "task" / "a").read_text() == "a\n"
    finally:
        hub.close()


async def test_the_final_write_fails_when_a_directory_is_where_the_result_deletes_a_file(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    task = root(sandbox) / "task"
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"b": None})
    await receive_push(hub, alice, None, hub.initial_tips())
    # since the seed, the task's directory has made b a directory of its own
    (task / "b").unlink()
    (task / "b").mkdir()
    (task / "b" / "mine").write_text("mine\n")
    with pytest.raises(RuntimeError, match="'b'|b, which the result deletes"):
        await final_write(hub, result, timeout=60)
    assert (task / "b" / "mine").read_text() == "mine\n"


async def test_the_final_write_runs_host_commands_to_its_own_deadline(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    result = commit(
        root(sandbox) / alice.dir, {".gitattributes": "a eol=lf\n", "a": "team\n"}
    )
    await receive_push(hub, alice, None, hub.initial_tips())
    # a host command's own bound, shorter than any command takes
    monkeypatch.setattr(git_channel, "_HOST_TIMEOUT", 1e-9)
    await final_write(hub, result, timeout=60)
    assert (root(sandbox) / "task" / "a").read_text() == "team\n"


class _SlowFile:
    """A temporary file whose writes of data take three seconds, as on a slow disk; `writes` records each such write as it starts."""

    def __init__(self, file: IO[bytes], writes: list[int]) -> None:
        self.file = file
        self.writes = writes

    def write(self, data: bytes) -> int:
        if data:
            self.writes.append(len(data))
            time.sleep(3)
        return self.file.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.file, name)

    def __enter__(self) -> "_SlowFile":
        return self

    def __exit__(self, *exc: object) -> None:
        self.file.close()


async def test_the_final_write_fails_at_its_deadline_while_host_input_is_slow_to_write(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    temporary_file = tempfile.TemporaryFile
    writes: list[int] = []
    monkeypatch.setattr(
        tempfile, "TemporaryFile", lambda: _SlowFile(temporary_file(), writes)
    )
    # the longest time other work waits for the event loop meanwhile
    longest = 0.0
    done = anyio.Event()

    async def tick() -> None:
        nonlocal longest
        while not done.is_set():
            before = anyio.current_time()
            await anyio.sleep(0.05)
            longest = max(longest, anyio.current_time() - before)

    started = anyio.current_time()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(tick)
        try:
            with pytest.raises(RuntimeError, match=r"did not finish within 0\.5"):
                await final_write(hub, result, timeout=0.5)
        finally:
            done.set()
    assert anyio.current_time() - started < 2
    assert longest < 1
    # the deadline passed while the write's input was being written
    assert writes


@pytest.mark.parametrize("below", [False, True])
async def test_the_final_write_makes_its_temporary_files_where_no_other_user_can_move_them(
    sandbox: _Recording,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    below: bool,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    # a directory every user can change, or a private one inside it
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    private = shared / "private"
    private.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(private if below else shared))
    name = f"inspect-swarm-test-{os.urandom(8).hex()}"
    monkeypatch.setattr(git_channel, "_scratch_name", lambda: name)
    sandbox.probes = [shared / name, private / name, Path("/tmp") / name]
    await final_write(hub, result, timeout=60)
    assert (root(sandbox) / "task" / "a").read_text() == "team\n"
    assert sandbox.seen == {Path("/tmp") / name}


async def test_the_final_write_sends_only_the_files_of_the_seed_and_the_result(
    sandbox: _Recording, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    commit(work, {"large": random.Random(0).randbytes(50_000).hex()})
    result = commit(work, {"large": None, "a": "team\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    sandbox.sent.clear()
    await final_write(hub, result, timeout=60)
    assert (root(sandbox) / "task" / "a").read_text() == "team\n"
    assert sandbox.sent and max(sandbox.sent) < 10_000


async def test_a_result_with_the_seeds_files_writes_nothing(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        git(work, "commit", "-q", "--allow-empty", "-m", "nothing")
        result = git(work, "rev-parse", "HEAD")
        await receive_push(hub, alice, None, hub.initial_tips())
        ran: list[list[str]] = []
        run = sandbox.exec

        async def recorded(
            cmd: list[str], *args: Any, **kwargs: Any
        ) -> ExecResult[str]:
            ran.append(cmd)
            return await run(cmd, *args, **kwargs)

        monkeypatch.setattr(sandbox, "exec", recorded)
        await final_write(hub, result, timeout=60)
        assert not (root(sandbox) / "task").exists()
        # no command, not even one to remove scratch the write never made
        assert ran == []
    finally:
        hub.close()


# whether the file system holding `directory` takes names that differ only in letter
# case for one entry
def _ignores_case(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.write_text("")
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


@pytest.mark.parametrize(
    "change,error,twins",
    [
        ({"a": None, "A": "a\n"}, "renames 'a' to 'A'", False),
        ({"d/x": None, "D/y": "y\n"}, "renames 'd' to 'D'", False),
        ({"A": "new\n"}, "adds 'A' beside 'a'", True),
        ({"e\u0301": "1\n", "\u00e9": "2\n"}, "adds .* beside", True),
    ],
    ids=["file", "directory", "beside", "normalization"],
)
async def test_the_final_write_refuses_a_change_of_letter_case_alone(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    change: dict[str, str | None],
    error: str,
    twins: bool,
) -> None:
    if twins and _ignores_case(root(sandbox)):
        pytest.skip("the file system takes the two names for one entry")
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # made in the index alone, so that a file system that ignores letter case cannot
    # keep the old spelling
    for name, content in change.items():
        if content is None:
            git(work, "rm", "-q", "--cached", name)
        else:
            blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=work,
                input=content,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            git(work, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    git(work, "commit", "-q", "-m", "case")
    result = git(work, "rev-parse", "HEAD")
    names = git(work, "ls-tree", "-r", "-z", "--name-only", result).split("\0")
    assert {n for n in change if change[n] is not None} <= set(names)
    assert not {n for n in change if change[n] is None} & set(names)
    await receive_push(hub, alice, None, hub.initial_tips())
    with pytest.raises(RuntimeError, match=error):
        await final_write(hub, result, timeout=60)
    assert (root(sandbox) / "task" / "a").read_text() == "a\n"
    assert "A" not in os.listdir(root(sandbox) / "task")


async def test_the_final_write_ends_at_its_deadline_while_checking_paths(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"new": "new\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    # a comparison as slow as a very large tree's
    original = git_channel._folded

    def slow(name: str) -> str:
        time.sleep(0.5)
        return original(name)

    monkeypatch.setattr(git_channel, "_folded", slow)
    ticks = 0
    elapsed = 0.0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(0.01)
            ticks += 1

    async with anyio.create_task_group() as tg:
        tg.start_soon(tick)
        start = time.monotonic()
        with pytest.raises(RuntimeError, match="did not finish within 0.5 seconds"):
            await final_write(hub, result, timeout=0.5)
        elapsed = time.monotonic() - start
        tg.cancel_scope.cancel()
    assert elapsed < 1.5
    # the event loop ran meanwhile
    assert ticks >= 10
    # nor did the write start once the check ended
    await anyio.sleep(0.6)
    assert not (root(sandbox) / "task" / "new").exists()


async def test_the_final_write_writes_a_file_that_becomes_a_directory_of_its_name(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"a": None, "a/x": "x\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert (task / "a" / "x").read_text() == "x\n"
    finally:
        hub.close()


class _Slow(LocalSandboxEnvironment):
    write_delay = 0.0
    cleanup_delay = 0.0
    # after the write, uncancellable, before it reports success
    finish_delay = 0.0

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        command = " ".join(cmd)
        if "read-tree --reset" in command:
            await anyio.sleep(self.write_delay)
        elif "rm -rf" in command:
            await anyio.sleep(self.cleanup_delay)
        result = await super().exec(cmd, *args, **kwargs)
        if "read-tree --reset" in command:
            with anyio.CancelScope(shield=True):
                await anyio.sleep(self.finish_delay)
        return result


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

        sandbox.write_delay = 0.2
        with anyio.CancelScope() as scope:
            scope.cancel()
            await final_write(hub, result, timeout=60)
        assert (root(sandbox) / "task" / "a").read_text() == "team\n"

        # a slow cleanup ends at the deadline, after a write that succeeded or not
        sandbox.write_delay, sandbox.cleanup_delay = 0, 5
        started = anyio.current_time()
        await final_write(hub, result, timeout=1)
        assert anyio.current_time() - started < 2
        sandbox.write_delay = 5
        started = anyio.current_time()
        with pytest.raises(RuntimeError, match=r"did not finish within 0\.5 seconds"):
            await final_write(hub, result, timeout=0.5)
        assert anyio.current_time() - started < 1.5
        # a write the provider reports done after the deadline has failed too
        sandbox.write_delay, sandbox.cleanup_delay, sandbox.finish_delay = 0, 0, 1
        with pytest.raises(RuntimeError, match=r"did not finish within 0\.5 seconds"):
            await final_write(hub, result, timeout=0.5)
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _Garbled(LocalSandboxEnvironment):
    """A clone whose git reports a number in a form the channel does not take."""

    field = ""
    value = ""

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        result = await super().exec(cmd, *args, **kwargs)
        # the push's probe, which reports `new`, and its pack, which reports `size`
        if not ("rev-list --boundary" in _script(cmd) or "push.pack" in _script(cmd)):
            return result
        lines = [
            f"{self.field} {self.value}" if line.startswith(f"{self.field} ") else line
            for line in result.stdout.splitlines()
        ]
        return ExecResult(
            result.success, result.returncode, "\n".join(lines) + "\n", ""
        )


@pytest.mark.parametrize("field", ["new", "size"])
@pytest.mark.parametrize("value", ["\u00b2", "9" * 5000], ids=["superscript", "long"])
async def test_a_push_whose_report_has_numbers_it_cannot_read_fails_as_a_tool_error(
    field: str, value: str
) -> None:
    sandbox = _Garbled()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        commit(root(sandbox) / alice.dir, {"a": "team\n"})
        sandbox.field, sandbox.value = field, value
        with pytest.raises(ToolError, match="git_push failed: the clone's git"):
            await receive_push(hub, alice, None, hub.initial_tips())
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _Crafted(LocalSandboxEnvironment):
    """A clone whose git hides the task's history from the push's checks and sends all of it."""

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if "pack-objects -q --revs" in _script(cmd):
            # the tip alone: every commit it reaches
            kwargs["input"] = ""
            cmd = [*cmd[:-1], "0"]
        result = await super().exec(cmd, *args, **kwargs)
        if "rev-list --boundary" in _script(cmd):
            lines = [
                "new 1" if line.startswith("new ") else line
                for line in result.stdout.splitlines()
                if not line.startswith(("boundary ", "common "))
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
        # the history from before the base reaches the task's root commit
        with pytest.raises(
            ToolError,
            match=f"reaches a root commit, {a}.*Rebase the work onto origin/main",
        ):
            await receive_push(hub, alice, "topic", hub.initial_tips())
        # nothing the push brought entered the hub, which is still shallow at the base
        assert subprocess.run(
            ["git", "--git-dir", str(hub.git_dir), "cat-file", "-e", a],
            capture_output=True,
        ).returncode
        assert (hub.git_dir / "shallow").read_text() == f"{hub.base}\n"
        assert not any((hub.root / "incoming").iterdir())

        # a push that passes brings in its own history and nothing else it sent
        git(work, "checkout", "-q", "main")
        new = commit(work, {"m": "m\n"})
        check = await receive_push(hub, alice, None, hub.initial_tips())
        assert (check.new, check.outcome) == (new, "update")
        hub_git(hub, "rev-list", "--objects", new, "--not", hub.seed)
        assert subprocess.run(
            ["git", "--git-dir", str(hub.git_dir), "cat-file", "-e", a],
            capture_output=True,
        ).returncode
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _BadPack(LocalSandboxEnvironment):
    """A clone whose push sends a large pack of a version git does not read."""

    async def read_file(self, file: str, text: bool = True, **kwargs: Any) -> Any:  # type: ignore[override]
        if file.endswith("/push.pack"):
            header = b"PACK" + (9).to_bytes(4, "big") + (1).to_bytes(4, "big")
            return header + bytes(2_000_000)
        return await super().read_file(file, text, **kwargs)  # type: ignore[call-overload]


async def test_a_pack_git_rejects_before_reading_it_all_is_refused() -> None:
    sandbox = _BadPack()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        commit(root(sandbox) / alice.dir, {"a": "team\n"})
        with pytest.raises(ToolError, match="git's object checks failed.*version"):
            await receive_push(hub, alice, None, hub.initial_tips())
        assert not any((hub.root / "incoming").iterdir())
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _Moving(LocalSandboxEnvironment):
    """A sandbox in which the caller's branches move while a fetch's probe runs."""

    tips: dict[str, str] = {}
    moved: dict[str, str] = {}

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        result = await super().exec(cmd, *args, **kwargs)
        if "cat-file --batch-check" in _script(cmd):
            self.tips.update(self.moved)
        return result


async def test_a_fetch_brings_the_branches_as_they_were_when_it_started() -> None:
    sandbox = _Moving()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        bob = await clone(hub, sandbox, "bob")
        commit(root(sandbox) / alice.dir, {"a": "team\n"})
        peer = (await receive_push(hub, alice, None, hub.initial_tips())).new
        tips = hub.initial_tips()
        sandbox.tips, sandbox.moved = tips, {"peer": peer}
        await fetch(hub, bob, tips)
        assert "peer" in tips
        refs = git(root(sandbox) / bob.dir, "for-each-ref", "--format=%(refname)")
        assert "refs/remotes/origin/main" in refs.split()
        assert "refs/remotes/origin/peer" not in refs.split()
    finally:
        hub.close()
        sandbox.directory.cleanup()


class _Outlived(LocalSandboxEnvironment):
    """A sandbox that keeps the next fetch's ref update for later, as a command that outlives its cancelled call runs later, and fails the call."""

    hold = False
    held: tuple[list[str], dict[str, Any]] | None = None

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        if self.hold and "update-ref --no-deref --stdin" in _script(cmd):
            self.hold, self.held = False, (cmd, kwargs)
            raise RuntimeError("cut off")
        return await super().exec(cmd, *args, **kwargs)


async def test_a_fetch_whose_ref_update_runs_after_a_later_fetch_moves_nothing_back() -> (
    None
):
    sandbox = _Outlived()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        bob = await clone(hub, sandbox, "bob")
        work = root(sandbox) / bob.dir
        commit(root(sandbox) / alice.dir, {"a": "one\n"})
        tips = {"main": (await receive_push(hub, alice, None, hub.initial_tips())).new}
        sandbox.hold = True
        with pytest.raises(ToolError, match="cut off"):
            await fetch(hub, bob, tips)
        commit(root(sandbox) / alice.dir, {"a": "two\n"})
        later = {"main": (await receive_push(hub, alice, None, tips)).new}
        await fetch(hub, bob, later)
        assert sandbox.held is not None
        cmd, kwargs = sandbox.held
        late = await LocalSandboxEnvironment.exec(sandbox, cmd, **kwargs)
        assert not late.success
        assert git(work, "rev-parse", "origin/main") == later["main"]
    finally:
        hub.close()
        sandbox.directory.cleanup()


async def test_a_push_whose_objects_cannot_enter_the_store_fails_and_the_hub_still_works(
    sandbox: LocalSandboxEnvironment, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = await clone(hub, sandbox, "alice")
    bob = await clone(hub, sandbox, "bob")
    new = commit(root(sandbox) / alice.dir, {"a": "team\n"})
    replace = os.replace
    store = hub.git_dir / "objects" / "pack"
    before = sorted(store.iterdir())

    # the store takes the pack but not its index
    def no_index(src: str | Path, dst: str | Path) -> None:
        if Path(dst).parent == store and str(dst).endswith(".idx"):
            raise OSError(28, "No space left on device")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", no_index)
    with pytest.raises(ToolError, match="git_push failed: .*No space left on device"):
        await receive_push(hub, alice, None, hub.initial_tips())
    monkeypatch.setattr(os, "replace", replace)
    assert sorted(store.iterdir()) == before
    assert not any((hub.root / "incoming").iterdir())
    check = await receive_push(hub, alice, None, hub.initial_tips())
    assert (check.new, check.outcome) == (new, "update")
    await fetch(hub, bob, {"main": new})
    assert git(root(sandbox) / bob.dir, "rev-parse", "origin/main") == new


@pytest.mark.skipif(
    os.geteuid() != 0, reason="needs root to give the task's repository another owner"
)
async def test_a_clone_can_be_made_from_a_task_repository_another_user_owns(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    hub = await seed_hub(sandbox, "task", "main")
    try:
        for path in [task, *task.rglob("*")]:
            os.lchown(path, 65534, 65534)
        target = await clone(hub, sandbox, "alice")
        assert git(root(sandbox) / target.dir, "rev-parse", "HEAD") == hub.seed
    finally:
        hub.close()


class _Interrupted(LocalSandboxEnvironment):
    """A sandbox whose command fails after it ran, as a provider's timeout would, noting what $TMPDIR held then."""

    marker = ""
    held: list[str] = []

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        result = await super().exec(cmd, *args, **kwargs)
        if self.marker and self.marker in _script(cmd):
            self.held = os.listdir(os.environ.get("TMPDIR", tempfile.gettempdir()))
            raise TimeoutError("interrupted")
        return result


async def test_temporary_directories_are_removed_when_a_transfer_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _Interrupted()
    make_task(sandbox)
    (root(sandbox) / "task" / "a").write_text("changed\n")
    scratch = tmp_path / "sandbox-tmp"
    scratch.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(scratch))
    try:
        sandbox.marker = "add -A"
        with pytest.raises(
            RuntimeError, match="seed the hub: TimeoutError: interrupted"
        ):
            await seed_hub(sandbox, "task", "main")
        assert sandbox.held and list(scratch.iterdir()) == []

        sandbox.marker = ""
        hub = await seed_hub(sandbox, "task", "main")
        try:
            alice = await clone(hub, sandbox, "alice")
            commit(root(sandbox) / alice.dir, {"a": "team\n"})
            sandbox.marker = "pack-objects -q --revs --stdout"
            sandbox.held = []
            with pytest.raises(ToolError, match="interrupted"):
                await receive_push(hub, alice, None, hub.initial_tips())
            assert sandbox.held and list(scratch.iterdir()) == []
        finally:
            hub.close()
    finally:
        sandbox.directory.cleanup()


async def test_a_provider_failure_while_making_a_clone_names_the_clone() -> None:
    sandbox = _Interrupted()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        for marker, failure in [
            ("git var GIT_AUTHOR_IDENT", "could not be made"),
            ("checkout -q -f -B", "could not check out 'main'"),
        ]:
            sandbox.marker = marker
            with pytest.raises(
                RuntimeError,
                match=f"the clone 'scratch/alice/work' in sandbox 'default' {failure}: TimeoutError: interrupted",
            ):
                await clone(hub, sandbox, "alice")
            shutil.rmtree(root(sandbox) / "scratch")
    finally:
        hub.close()
        sandbox.directory.cleanup()


async def test_a_path_with_a_leading_hyphen_and_a_colon_works_throughout(
    sandbox: LocalSandboxEnvironment,
) -> None:
    _, b = make_task(sandbox, "-t:x")
    (root(sandbox) / "-t:x" / "a").write_text("changed\n")
    hub = await seed_hub(sandbox, "-t:x", "main")
    try:
        assert hub.base == b and hub.seed != b
        alice = GitTarget(sandbox, "-alice:work")
        await make_clone(
            hub,
            alice,
            source="-t:x",
            member="alice",
            tips=hub.initial_tips(),
            sandbox_name="default",
        )
        result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert (root(sandbox) / "-t:x" / "a").read_text() == "team\n"
    finally:
        hub.close()


async def test_repositories_the_channel_makes_are_sha1_whatever_the_default(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root(sandbox) / "task").mkdir()
    (root(sandbox) / "task" / "f").write_text("f\n")
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        result = commit(root(sandbox) / alice.dir, {"g": "g\n"})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert (root(sandbox) / "task" / "g").read_text() == "g\n"
    finally:
        hub.close()


# the image of the users-isolation Docker tests, which has git; its working directory
# is root's, which no other user can enter
_DOCKER_COMPOSE = """\
services:
  default:
    build:
      context: {context}
    image: inspect-swarm-isolation-test
    command: tail -f /dev/null
    init: true
    network_mode: none
    working_dir: /root
"""


@solver
def _member_clone() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        env = sample_sandbox()
        await check_sandbox_git(env, "default", default=True)
        await check_sandbox_git(env, "default", user="member")
        hub = await seed_hub(env, "/task", "main")
        try:
            await make_clone(
                hub,
                GitTarget(env, "/work/clone", user="member"),
                source="/task",
                member="alice",
                tips=hub.initial_tips(),
                sandbox_name="default",
            )
        finally:
            hub.close()
        listed = await env.exec(
            ["sh", "-c", "stat -c %U /work/clone/.git && cat /work/clone/f"],
            cwd="/",
        )
        state.metadata["clone"] = listed.stdout
        return state

    return solve


@pytest.mark.slow
def test_a_member_clone_is_made_when_the_services_working_directory_is_roots_own(
    tmp_path: Path,
) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text(
        _DOCKER_COMPOSE.format(context=Path(__file__).parent / "isolation")
    )
    setup = (
        "useradd -m member && mkdir /work && chown member /work"
        " && mkdir /task && cd /task && git init -q -b main && echo f > f"
        " && git add f && git -c user.name=t -c user.email=t@x commit -qm f"
    )
    [log] = eval(
        Task(
            dataset=[Sample(input="x", setup=setup)],
            solver=_member_clone(),
            sandbox=("docker", str(compose)),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None, sample.error.message
    assert sample.metadata["clone"].split() == ["member", "f"]
