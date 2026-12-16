import hashlib
import os
import random
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import IO, Any, TypeVar, cast

import anyio
import pytest
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment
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
    (task / "extra").write_text("excluded by an inherited setting\n")
    before = snapshot(task / ".git", object_times=False)
    with monkeypatch.context() as env:
        # git environment the sandbox's commands inherit, pointing at the task's files,
        # with settings to keep and one that would run the hook
        env.setenv("GIT_OBJECT_DIRECTORY", str(task / ".git" / "objects"))
        env.setenv("GIT_INDEX_FILE", str(task / ".git" / "index"))
        env.setenv("GIT_CONFIG_COUNT", "1")
        env.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
        env.setenv("GIT_CONFIG_VALUE_0", str(excludes))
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


async def test_seeding_a_plain_directory_runs_no_file_system_monitor(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root(sandbox) / "task").mkdir()
    (root(sandbox) / "task" / "f").write_text("f\n")
    marker = tmp_path / "marker"
    config = tmp_path / "gitconfig"
    config.write_text(f'[core]\n\tfsmonitor = "touch {marker}; false"\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    hub = await seed_hub(sandbox, "task", "main")
    hub.close()
    assert not marker.exists()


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
    elif setup in ("repo", "large", "bad_head"):
        make_task(sandbox)
        if setup == "bad_head":
            (task / ".git" / "refs" / "heads" / "main").write_text("1" * 40 + "\n")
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
    "kind", ["plain", "repository", "state_name", "unused", "disabled"]
)
async def test_seeding_refuses_files_a_clean_filter_would_stage(
    sandbox: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    # a clean filter in the global configuration, as Git LFS installs one, or one
    # named as git names an attribute's state
    marker = tmp_path / "marker"
    config = tmp_path / "gitconfig"
    driver = "set" if kind == "state_name" else "mark"
    # a driver with an empty command, which git does not run
    clean = '""' if kind == "disabled" else f'"touch {marker}; cat"'
    config.write_text(f'[filter "{driver}"]\n\tclean = {clean}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    task = root(sandbox) / "task"
    if kind == "plain":
        task.mkdir()
    else:
        make_task(sandbox)
    (task / "x.bin").write_text("x\n")
    if kind != "unused":
        (task / ".gitattributes").write_text(f"*.bin filter={driver}\n")
    if kind not in ("unused", "disabled"):
        with pytest.raises(RuntimeError, match=f"select the clean filter {driver} "):
            await seed_hub(sandbox, "task", "main")
        assert not marker.exists()
    else:
        hub = await seed_hub(sandbox, "task", "main")
        hub.close()


async def test_seeding_runs_no_clean_filter_on_files_git_takes_from_the_index(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    # a clean filter in the global configuration, as Git LFS installs one
    marker = tmp_path / "marker"
    config = tmp_path / "gitconfig"
    config.write_text(f'[filter "mark"]\n\tclean = "touch {marker}; cat"\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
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


async def test_a_host_that_cannot_make_the_hubs_directory_names_the_path(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    monkeypatch.setattr(tempfile, "tempdir", str(root(sandbox) / "missing"))
    with pytest.raises(
        RuntimeError,
        match="'task' in the default sandbox: the host could not make a directory for the hub: FileNotFoundError",
    ):
        await seed_hub(sandbox, "task", "main")


async def test_seeding_refuses_a_host_hub_inside_the_local_task(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    inside = root(sandbox) / "task" / "build"
    monkeypatch.setattr(tempfile, "tempdir", str(inside))
    with pytest.raises(
        RuntimeError, match="host's temporary directory .* lies inside it"
    ):
        await seed_hub(sandbox, "task", "main")
    assert list(inside.iterdir()) == [inside / "out"]


# Clones


async def test_a_shared_clone_names_its_one_remote_origin(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[clone]\n\tdefaultRemoteName = upstream\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    alice = await clone(hub, sandbox, "alice")
    assert git(root(sandbox) / alice.dir, "remote") == "origin"


async def test_a_clone_in_a_shared_sandbox_keeps_the_task_history_and_starts_at_the_seed(
    sandbox: LocalSandboxEnvironment,
) -> None:
    a, b = make_task(sandbox)
    (root(sandbox) / "task" / "a").write_text("changed\n")
    # a tag the clone inherits, named like the branch's upstream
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
        mine = root(own) / "task"
        git(mine, "remote", "add", "origin", "https://example.com/t.git")
        # configuration and refs the image left that the channel's own must outrank
        git(mine, "config", "committer.name", "image")
        git(mine, "config", "author.email", "image@example.com")
        git(mine, "branch", "origin/main")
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


@pytest.mark.parametrize("force", ["+", ""])
async def test_a_single_branch_clone_maps_every_branch_of_origin(
    sandbox: LocalSandboxEnvironment, force: str
) -> None:
    make_task(sandbox, "full")
    url = f"file://{root(sandbox)}/full"
    git(root(sandbox), "clone", "-q", "--depth=1", url, "task")
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    try:
        # a clone that maps origin's one branch alone, as a shallow clone does, with or
        # without the force marker
        git(root(own), "clone", "-q", "--depth=1", url, "task")
        work = root(own) / "task"
        git(
            work,
            "config",
            "remote.origin.fetch",
            f"{force}refs/heads/main:refs/remotes/origin/main",
        )
        target = GitTarget(own, "task")
        await make_clone(
            hub,
            target,
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="own",
        )
        assert git(work, "config", "--get-all", "remote.origin.fetch") == (
            "+refs/heads/*:refs/remotes/origin/*"
        )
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
        sandbox.directory.cleanup()
        own.directory.cleanup()


@pytest.mark.parametrize(
    "kind",
    [
        "sha256",
        "push_rewrite",
        "identity",
        "origin_ref",
        "worktree",
        "symbolic",
        "case_alias",
        "case_directory",
        "inherited_refspec",
        "member_name",
        "unicode_alias",
    ],
)
async def test_member_repositories_the_channel_cannot_use_are_refused(
    sandbox: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    (root(sandbox) / "task").mkdir()
    (root(sandbox) / "task" / "f").write_text("f\n")
    hub = await seed_hub(sandbox, "task", "desk" if kind == "unicode_alias" else "main")
    own = LocalSandboxEnvironment()
    member = "bob"
    try:
        work = root(own) / "task"
        work.mkdir()
        if kind == "sha256":
            git(work, "init", "-q", "--object-format=sha256")
            error = "object format is sha256"
        elif kind == "push_rewrite":
            config = tmp_path / "gitconfig"
            config.write_text(f'[url "/elsewhere"]\n\tpushInsteadOf = {ORIGIN_URL}\n')
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
            error = "configuration that sends origin elsewhere"
        elif kind == "identity":
            git(work, "init", "-q")
            # git environment the sandbox's commands inherit
            monkeypatch.setenv("GIT_COMMITTER_EMAIL", "image@example.com")
            error = "gives commits another committer"
        elif kind == "origin_ref":
            git(work, "init", "-q")
            commit(work, {"f": "f\n"})
            git(work, "update-ref", "refs/remotes/origin", "HEAD")
            error = "a ref named refs/remotes/origin"
        elif kind == "worktree":
            # a linked worktree, whose git directory lies in another repository
            main = root(own) / "main"
            main.mkdir()
            git(main, "init", "-q", "-b", "main")
            commit(main, {"f": "f\n"})
            git(main, "worktree", "add", "-q", "-b", "wt", str(work))
            error = "a git repository whose files lie elsewhere"
        elif kind == "symbolic":
            git(work, "init", "-q", "-b", "other")
            commit(work, {"f": "f\n"})
            git(work, "symbolic-ref", "refs/heads/main", "refs/heads/other")
            error = "refs/heads/main is a symbolic ref"
        elif kind == "case_alias":
            git(work, "init", "-q", "-b", "Main")
            commit(work, {"f": "f\n"})
            error = "refs/heads/Main and refs/heads/main have a name or directory that differs only in letter case"
        elif kind == "case_directory":
            # on a file system that ignores case, main would be written as Main/x's
            # directory
            git(work, "init", "-q", "-b", "other")
            commit(work, {"f": "f\n"})
            git(work, "branch", "Main/x")
            error = "refs/heads/Main/x and refs/heads/main have a name or directory"
        elif kind == "member_name":
            git(work, "init", "-q")
            member = "bob,"
            error = "cannot give commits the member's name bob, as it is"
        elif kind == "unicode_alias":
            # a long s, which a file system that ignores case takes for s
            git(work, "init", "-q", "-b", "de\u017fk")
            commit(work, {"f": "f\n"})
            error = "refs/heads/de\u017fk and refs/heads/desk have a name or directory that differs only in letter case"
        else:
            git(work, "init", "-q")
            config = tmp_path / "gitconfig"
            config.write_text(
                '[remote "origin"]\n\tfetch = +refs/heads/main:refs/remotes/origin/main\n'
            )
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
            error = "configuration outside the clone that adds an origin fetch refspec"
        with pytest.raises(RuntimeError, match=f"'own'.*{error}"):
            await make_clone(
                hub,
                GitTarget(own, "task"),
                source=None,
                member=member,
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
    finally:
        hub.close()
        own.directory.cleanup()


@pytest.mark.parametrize("kind", ["trustctime", "recorded", "file_mode"])
async def test_a_reused_clone_writes_each_tracked_file_as_the_seed_has_it(
    sandbox: LocalSandboxEnvironment, kind: str
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "run.sh").write_text("echo run\n")
    (task / "run.sh").chmod(0o755)
    commit(task, {})
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        shutil.copytree(task, work, symlinks=True)
        if kind == "trustctime":
            git(work, "config", "core.trustctime", "false")
            # an edit of the same size that keeps the time git recorded
            os.utime(work / "a", (1_000_000_000, 1_000_000_000))
            git(work, "update-index", "-q", "--refresh")
            # git compares the change time in whole seconds
            await anyio.sleep(1.1)
            (work / "a").write_text("z\n")
            os.utime(work / "a", (1_000_000_000, 1_000_000_000))
        elif kind == "recorded":
            # an index whose entry for an edited file has the seed's blob and the
            # edited file's size and times
            seed_blob = git(work, "rev-parse", ":a")
            (work / "a").write_text("z\n")
            os.utime(work / "a", (1_000_000_000, 1_000_000_000))
            git(work, "add", "a")
            edited = git(work, "rev-parse", ":a")
            index = (work / ".git" / "index").read_bytes()[:-20]
            index = index.replace(bytes.fromhex(edited), bytes.fromhex(seed_blob))
            (work / ".git" / "index").write_bytes(index + hashlib.sha1(index).digest())
            assert git(work, "status", "--porcelain") == ""
        else:
            # a repository that ignores executable bits, whose script lost its own
            git(work, "config", "core.fileMode", "false")
            (work / "run.sh").chmod(0o644)
            git(work, "update-index", "-q", "--refresh")
        await make_clone(
            hub,
            GitTarget(own, "task"),
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="own",
        )
        assert (work / "a").read_text() == "a\n"
        assert os.access(work / "run.sh", os.X_OK)
    finally:
        hub.close()
        own.directory.cleanup()


async def test_a_clone_writes_files_as_committed_without_their_smudge_filter(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 1\n"
    commit(task, {".gitattributes": "*.bin filter=mark\n", "x.bin": pointer})
    hub = await seed_hub(sandbox, "task", "main")
    try:
        # a required smudge filter that cannot run here, as Git LFS's cannot without
        # its remote; and a hook that would refuse every ref the clone writes
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        (hooks / "reference-transaction").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "reference-transaction").chmod(0o755)
        config = tmp_path / "gitconfig"
        config.write_text(
            f'[filter "mark"]\n\tsmudge = false\n\trequired = true\n[core]\n\thooksPath = {hooks}\n'
        )
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        alice = await clone(hub, sandbox, "alice")
        assert (root(sandbox) / alice.dir / "x.bin").read_text() == pointer
    finally:
        hub.close()


async def test_a_clone_that_would_write_the_seeds_links_as_files_is_refused(
    sandbox: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    (task / "link").symlink_to("a")
    commit(task, {})
    hub = await seed_hub(sandbox, "task", "main")
    try:
        config = tmp_path / "gitconfig"
        config.write_text("[core]\n\tsymlinks = false\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        with pytest.raises(RuntimeError, match="core.symlinks set to false"):
            await clone(hub, sandbox, "alice")
    finally:
        hub.close()


@pytest.mark.parametrize("driver", [True, False])
async def test_a_reused_clone_with_a_smudge_filter_configured_is_refused(
    sandbox: LocalSandboxEnvironment, driver: bool
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 1\n"
    commit(task, {".gitattributes": "*.bin filter=lfs\n", "x.bin": pointer})
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        shutil.copytree(task, work, symlinks=True)
        # the image's content for the file, which its smudge filter put in place
        (work / "x.bin").write_text("asset\n")
        target = GitTarget(own, "task")
        clone = make_clone(
            hub,
            target,
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="own",
        )
        if driver:
            git(work, "config", "filter.lfs.smudge", "cat")
            with pytest.raises(
                RuntimeError, match=r"'own'.*filter configured \(filter\.lfs\.smudge\)"
            ):
                await clone
            assert (work / "x.bin").read_text() == "asset\n"
        else:
            await clone
            assert (work / "x.bin").read_text() == pointer
    finally:
        hub.close()
        own.directory.cleanup()


async def test_fetches_run_no_hook_of_the_clone(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        shutil.copytree(root(sandbox) / "task", work, symlinks=True)
        # a hook that would write into the member's working tree
        hook = work / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch hooked\ncat > /dev/null\n")
        hook.chmod(0o755)
        target = GitTarget(own, "task")
        await make_clone(
            hub,
            target,
            source=None,
            member="bob",
            tips=hub.initial_tips(),
            sandbox_name="own",
        )
        await fetch(hub, target, {**hub.initial_tips(), "peer": hub.seed})
        assert git(work, "rev-parse", "origin/peer") == hub.seed
        assert not (work / "hooked").exists()
    finally:
        hub.close()
        own.directory.cleanup()


@pytest.mark.parametrize(
    "setup,named",
    [
        ([["config", "core.sparseCheckout", "true"]], "a sparse checkout"),
        ([["config", "index.sparse", "true"]], "a sparse checkout"),
        ([["config", "core.splitIndex", "true"]], "a split index"),
        ([["update-index", "--split-index"]], "a split index"),
        ([["update-index", "--skip-worktree", "a"]], "skip-worktree entries"),
        ([["config", "core.worktree", ".."]], "a working tree elsewhere"),
        ([["replace", "HEAD", "HEAD~1"]], "replacement objects"),
        (
            [
                [
                    "config",
                    "remote.origin.fetch",
                    "+refs/heads/a:refs/remotes/origin/a",
                ],
                [
                    "config",
                    "--add",
                    "remote.origin.fetch",
                    "+refs/heads/b:refs/remotes/origin/b",
                ],
            ],
            "an origin fetch refspec",
        ),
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
        ([["config", "includeIf.onbranch:main.path", "x"]], "conditional includes"),
        ([["config", "core.fsmonitor", "true"]], "a file system monitor"),
        ([["config", "remote.origin.pushurl", "/elsewhere"]], "a push URL"),
        ([["config", "remote.pushDefault", "other"]], "a default push remote"),
        ([["config", "branch.old.pushRemote", "other"]], "a default push remote"),
        (
            [["config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/o/*"]],
            "an origin fetch refspec",
        ),
    ],
)
async def test_repositories_with_git_settings_the_channel_does_not_support_are_refused(
    sandbox: LocalSandboxEnvironment, setup: list[list[str]], named: str
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    own = LocalSandboxEnvironment()
    try:
        # a member's own repository with the setting
        shutil.copytree(task, root(own) / "task", symlinks=True)
        for args in setup:
            git(root(own) / "task", *args)
        hub = await seed_hub(sandbox, "task", "main")
        try:
            with pytest.raises(RuntimeError, match=f"'own'.* uses {named}"):
                await make_clone(
                    hub,
                    GitTarget(own, "task"),
                    source=None,
                    member="bob",
                    tips=hub.initial_tips(),
                    sandbox_name="own",
                )
        finally:
            hub.close()
        # the task's repository with the setting
        for args in setup:
            git(task, *args)
        with pytest.raises(RuntimeError, match=f"'task'.* uses {named}"):
            await seed_hub(sandbox, "task", "main")
    finally:
        own.directory.cleanup()


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root removes files from a read-only directory"
)
@pytest.mark.parametrize("language", ["", "de"])
async def test_a_clone_whose_checkout_cannot_remove_a_file_is_refused(
    sandbox: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    if language:
        # a locale in which git would report the failure in another language
        for name in ("LANGUAGE", "LANG", "LC_ALL", "LC_MESSAGES"):
            monkeypatch.setenv(name, "de_DE.UTF-8" if name != "LANGUAGE" else "de")
    make_task(sandbox)
    task = root(sandbox) / "task"
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        # a member's own copy of the repository, and a seed that removes d/x
        shutil.copytree(task, work, symlinks=True)
        (task / "d" / "x").unlink()
        hub = await seed_hub(sandbox, "task", "main")
        (work / "d").chmod(0o555)
        try:
            with pytest.raises(RuntimeError, match="unable to unlink 'd/x'"):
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
            hub.close()
    finally:
        own.directory.cleanup()


async def test_a_partial_member_repository_is_refused_before_it_fetches_anything(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    try:
        # a partial clone of the task that holds none of its objects
        work = root(own) / "task"
        work.mkdir()
        git(work, "init", "-q")
        for key, value in [
            ("core.repositoryformatversion", "1"),
            ("extensions.partialClone", "origin"),
            ("remote.origin.url", str(root(sandbox) / "task")),
            ("remote.origin.promisor", "true"),
        ]:
            git(work, "config", key, value)
        # a replacement ref naming an object only the remote holds
        (work / ".git" / "refs" / "replace").mkdir(parents=True, exist_ok=True)
        (work / ".git" / "refs" / "replace" / hub.seed).write_text(f"{hub.seed}\n")
        with pytest.raises(RuntimeError, match="a partial clone"):
            await make_clone(
                hub,
                GitTarget(own, "task"),
                source=None,
                member="bob",
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
        assert git(work, "count-objects", "-v").splitlines()[:3] == [
            "count: 0",
            "size: 0",
            "in-pack: 0",
        ]
    finally:
        hub.close()
        own.directory.cleanup()


async def test_a_member_directory_whose_git_directory_git_cannot_read_is_refused(
    sandbox: LocalSandboxEnvironment,
) -> None:
    (root(sandbox) / "task").mkdir()
    hub = await seed_hub(sandbox, "task", "main")
    own = LocalSandboxEnvironment()
    try:
        # an empty .git inside another repository, which git would find instead
        outer = root(own) / "outer"
        outer.mkdir()
        git(outer, "init", "-q")
        commit(outer, {"f": "f\n"})
        (outer / "task" / ".git").mkdir(parents=True)
        config = (outer / ".git" / "config").read_text()
        with pytest.raises(RuntimeError, match="does not read as a repository"):
            await make_clone(
                hub,
                GitTarget(own, "outer/task"),
                source=None,
                member="bob",
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
        assert (outer / ".git" / "config").read_text() == config
    finally:
        hub.close()
        own.directory.cleanup()


async def test_a_clone_checks_out_the_seed_without_the_repositorys_hooks(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    own = LocalSandboxEnvironment()
    work = root(own) / "task"
    try:
        shutil.copytree(task, work, symlinks=True)
        hook = work / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\necho hooked > a\n")
        hook.chmod(0o755)
        # git runs this one whenever it writes the index
        hook = work / ".git" / "hooks" / "post-index-change"
        hook.write_text("#!/bin/sh\ntouch indexed\n")
        hook.chmod(0o755)
        hub = await seed_hub(sandbox, "task", "main")
        try:
            await make_clone(
                hub,
                GitTarget(own, "task"),
                source=None,
                member="bob",
                tips=hub.initial_tips(),
                sandbox_name="own",
            )
        finally:
            hub.close()
        assert (work / "a").read_text() == "a\n"
        assert not (work / "indexed").exists()
    finally:
        own.directory.cleanup()


async def test_a_member_repository_missing_objects_of_the_base_is_refused(
    sandbox: LocalSandboxEnvironment,
) -> None:
    make_task(sandbox)
    own = LocalSandboxEnvironment()
    try:
        shutil.copytree(root(sandbox) / "task", root(own) / "task", symlinks=True)
        work = root(own) / "task"
        blob = git(work, "rev-parse", "main:a")
        (work / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        hub = await seed_hub(sandbox, "task", "main")
        try:
            with pytest.raises(RuntimeError, match="lacks objects of the .* base"):
                await make_clone(
                    hub,
                    GitTarget(own, "task"),
                    source=None,
                    member="bob",
                    tips=hub.initial_tips(),
                    sandbox_name="own",
                )
            assert git(work, "for-each-ref", "refs/remotes") == ""
        finally:
            hub.close()
    finally:
        own.directory.cleanup()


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


async def test_fetch_replaces_stale_origin_refs_and_leaves_the_rest_alone(
    sandbox: LocalSandboxEnvironment, hub: Hub
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    git(work, "update-ref", "refs/remotes/origin/feature", hub.seed)
    git(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    # a wanted ref that points to a local branch, and a stale one that points nowhere
    keep = git(work, "rev-parse", "HEAD~1")
    git(work, "branch", "keep", keep)
    git(work, "symbolic-ref", "refs/remotes/origin/sym", "refs/heads/keep")
    git(work, "symbolic-ref", "refs/remotes/origin/dangling", "refs/heads/nothing")
    git(work, "update-ref", "refs/remotes/origin/no\u00a0break", hub.seed)
    # a wanted ref that points to a stale one
    git(work, "update-ref", "refs/remotes/origin/stale", keep)
    git(work, "symbolic-ref", "refs/remotes/origin/to", "refs/remotes/origin/stale")
    git(work, "tag", "mine")
    (work / "a").write_text("unsaved\n")
    tips = {"main": hub.seed, "topic/x": hub.seed, "sym": hub.seed, "to": hub.seed}
    await fetch(hub, alice, tips)
    assert git(
        work, "for-each-ref", "--format=%(refname)", "refs/remotes"
    ) == "\n".join(
        f"refs/remotes/origin/{name}" for name in ["main", "sym", "to", "topic/x"]
    )
    for name in ("sym", "to"):
        assert subprocess.run(
            ["git", "symbolic-ref", "-q", f"refs/remotes/origin/{name}"], cwd=work
        ).returncode
    assert git(work, "rev-parse", "origin/to") == hub.seed
    assert git(work, "rev-parse", "mine", "keep").split() == [hub.seed, keep]
    assert (work / "a").read_text() == "unsaved\n"
    # no branches at all is a caller's error, which changes no ref
    refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
    with pytest.raises(ValueError, match="got none"):
        await fetch(hub, alice, {})
    assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("locked", "cannot lock ref"),
        ("below", "origin/old, .* is in the way of refs/remotes/origin/old/x.*delete"),
        ("above", "origin/new/x, .* is in the way of refs/remotes/origin/new\\b"),
        ("alias", "refs/remotes/Origin/x, of a remote whose name differs"),
    ],
)
async def test_a_fetch_that_cannot_make_origins_refs_whole_changes_none(
    sandbox: LocalSandboxEnvironment, hub: Hub, kind: str, error: str
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    # stale refs, which a fetch that changes anything deletes
    git(work, "update-ref", "refs/remotes/origin/stale", hub.seed)
    git(work, "update-ref", "refs/remotes/origin/old", hub.seed)
    git(work, "update-ref", "refs/remotes/origin/new/x", hub.seed)
    tips = {"main": hub.seed, "other": hub.seed}
    if kind == "locked":
        # git cannot write one of the wanted refs
        lock = work / ".git" / "refs" / "remotes" / "origin" / "other.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    elif kind == "below":
        tips["old/x"] = hub.seed
    elif kind == "above":
        tips["new"] = hub.seed
    else:
        git(work, "update-ref", "refs/remotes/Origin/x", hub.seed)
    refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
    with pytest.raises(ToolError, match=error):
        await fetch(hub, alice, tips)
    assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs


async def test_a_fetch_that_cannot_list_the_clones_origin_refs_changes_none(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await clone(hub, sandbox, "alice")
    work = root(sandbox) / alice.dir
    git(work, "update-ref", "refs/remotes/origin/stale", hub.seed)
    refs = git(work, "for-each-ref", "refs/heads/", "refs/remotes/")
    # a git that fails to list origin's refs
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "git").write_text(
        '#!/bin/sh\ncase "$*" in *"for-each-ref --format=%(refname) refs/remotes/origin/"*) exit 1 ;; esac\n'
        f'exec {shutil.which("git")} "$@"\n'
    )
    (bin / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(ToolError, match="git_fetch failed"):
        await fetch(hub, alice, {"main": hub.seed, "other": hub.seed})
    monkeypatch.undo()
    assert git(work, "for-each-ref", "refs/heads/", "refs/remotes/") == refs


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
    assert len(refs.splitlines()) == 1200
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


async def test_a_fetch_refuses_a_clone_whose_history_is_shallow_after_the_base(
    sandbox: LocalSandboxEnvironment, hub: Hub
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
    with pytest.raises(ToolError, match="shallow after the shared repository"):
        await fetch(hub, target, tips)
    assert git(work, "rev-parse", "origin/main") == hub.seed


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
    """A temporary file whose writes take three seconds, as on a slow disk."""

    def __init__(self, file: IO[bytes]) -> None:
        self.file = file

    def write(self, data: bytes) -> int:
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
    monkeypatch.setattr(tempfile, "TemporaryFile", lambda: _SlowFile(temporary_file()))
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


async def test_the_final_write_refuses_a_path_that_now_leaves_the_sample_directory(
    sandbox: LocalSandboxEnvironment, hub: Hub, tmp_path: Path
) -> None:
    alice = await clone(hub, sandbox, "alice")
    result = commit(root(sandbox) / alice.dir, {"a": "team\n"})
    await receive_push(hub, alice, None, hub.initial_tips())
    # since the seed, the task's directory has become a link to one outside
    task = root(sandbox) / "task"
    shutil.move(task, tmp_path / "task")
    task.symlink_to(tmp_path / "task")
    with pytest.raises(RuntimeError, match="must be relative and resolve"):
        await final_write(hub, result, timeout=60)
    assert (tmp_path / "task" / "a").read_text() == "a\n"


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
    sandbox: LocalSandboxEnvironment,
) -> None:
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        git(work, "commit", "-q", "--allow-empty", "-m", "nothing")
        result = git(work, "rev-parse", "HEAD")
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        assert not (root(sandbox) / "task").exists()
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
    result = commit(root(sandbox) / alice.dir, change)
    await receive_push(hub, alice, None, hub.initial_tips())
    with pytest.raises(RuntimeError, match=error):
        await final_write(hub, result, timeout=60)
    assert (root(sandbox) / "task" / "a").read_text() == "a\n"
    assert "A" not in os.listdir(root(sandbox) / "task")


@pytest.mark.parametrize("kind", ["file_to_directory", "case_variant_deleted"])
async def test_the_final_write_writes_changes_that_keep_names_with_their_letter_case(
    sandbox: LocalSandboxEnvironment, kind: str
) -> None:
    make_task(sandbox)
    task = root(sandbox) / "task"
    if kind == "case_variant_deleted":
        if _ignores_case(task):
            pytest.skip("the file system takes the two names for one entry")
        (task / "A").write_text("A\n")
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        work = root(sandbox) / alice.dir
        if kind == "file_to_directory":
            result = commit(work, {"a": None, "a/x": "x\n"})
        else:
            result = commit(work, {"a": None})
        await receive_push(hub, alice, None, hub.initial_tips())
        await final_write(hub, result, timeout=60)
        if kind == "file_to_directory":
            assert (task / "a" / "x").read_text() == "x\n"
        else:
            assert "a" not in os.listdir(task)
            assert (task / "A").read_text() == "A\n"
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
            kwargs["input"] = ""  # the tip alone: every commit it reaches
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
    """A sandbox that keeps the next command whose script has `hold` for later, as a command that outlives its cancelled call runs later, and fails the call; it runs the kept command just before the next one whose script has `release`."""

    hold = ""
    release = ""
    held: tuple[list[str], dict[str, Any]] | None = None
    late: ExecResult[str] | None = None

    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        script = _script(cmd)
        if self.hold and self.hold in script:
            self.hold, self.held = "", (cmd, kwargs)
            raise RuntimeError("cut off")
        if self.release and self.release in script and self.held:
            self.release = ""
            held, kept = self.held
            self.late = await super().exec(held, **kept)
        return await super().exec(cmd, *args, **kwargs)


@pytest.mark.parametrize("kind", ["moved", "adopted"])
async def test_a_fetch_whose_ref_update_runs_after_a_later_fetch_changes_nothing(
    kind: str,
) -> None:
    sandbox = _Outlived()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        alice = await clone(hub, sandbox, "alice")
        bob = await clone(hub, sandbox, "bob")
        work = root(sandbox) / bob.dir
        if kind == "moved":
            # the later fetch moves the branch on
            commit(root(sandbox) / alice.dir, {"a": "one\n"})
            tips = {
                "main": (await receive_push(hub, alice, None, hub.initial_tips())).new
            }
            later = tips
        else:
            # the later fetch keeps, at the same commit, a ref the earlier one removes
            git(work, "update-ref", "refs/remotes/origin/peer", hub.seed)
            tips = hub.initial_tips()
            later = {**tips, "peer": hub.seed}
        sandbox.hold = "update-ref --no-deref --stdin"
        with pytest.raises(ToolError, match="cut off"):
            await fetch(hub, bob, tips)
        if kind == "moved":
            commit(root(sandbox) / alice.dir, {"a": "two\n"})
            later = {"main": (await receive_push(hub, alice, None, tips)).new}
        await fetch(hub, bob, later)
        refs = git(work, "for-each-ref", "refs/remotes/")
        assert sandbox.held is not None
        cmd, kwargs = sandbox.held
        late = await LocalSandboxEnvironment.exec(sandbox, cmd, **kwargs)
        assert not late.success
        assert git(work, "for-each-ref", "refs/remotes/") == refs
        assert git(work, "rev-parse", "origin/main") == later["main"]
    finally:
        hub.close()
        sandbox.directory.cleanup()


async def test_a_fetch_whose_probe_runs_during_a_later_fetch_leaves_it_whole() -> None:
    sandbox = _Outlived()
    make_task(sandbox)
    hub = await seed_hub(sandbox, "task", "main")
    try:
        bob = await clone(hub, sandbox, "bob")
        sandbox.hold = "hash-object -w --stdin"
        with pytest.raises(ToolError, match="cut off"):
            await fetch(hub, bob, hub.initial_tips())
        # the earlier fetch's probe runs between the later fetch's probe and its update
        sandbox.release = "update-ref --no-deref --stdin"
        await fetch(hub, bob, {**hub.initial_tips(), "peer": hub.seed})
        assert sandbox.late is not None
        assert not sandbox.late.success
        assert "a later fetch of this clone has started" in sandbox.late.stdout
        work = root(sandbox) / bob.dir
        assert git(work, "rev-parse", "origin/peer") == hub.seed
    finally:
        hub.close()
        sandbox.directory.cleanup()


async def test_a_fetch_that_meets_a_later_fetchs_new_ref_while_listing_deletes_none(
    sandbox: LocalSandboxEnvironment,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bob = await clone(hub, sandbox, "bob")
    work = root(sandbox) / bob.dir
    # a git that, just after the fetch lists origin's refs, does what a later fetch
    # does: marks itself the clone's latest, then makes a ref
    bin = tmp_path / "bin"
    bin.mkdir()
    real = shutil.which("git")
    (bin / "git").write_text(
        f'#!/bin/sh\n{real} "$@" || exit\n'
        'case "$*" in *"for-each-ref --format=%(refname) refs/remotes/origin/"*)\n'
        f"  epoch=$(echo later | {real} hash-object -w --stdin)\n"
        f'  {real} update-ref refs/swarm/fetch-epoch "$epoch"\n'
        f"  {real} update-ref refs/remotes/origin/peer {hub.seed} ;;\n"
        "esac\n"
    )
    (bin / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(ToolError, match="git_fetch failed"):
        await fetch(hub, bob, hub.initial_tips())
    monkeypatch.undo()
    assert git(work, "rev-parse", "origin/peer") == hub.seed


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
