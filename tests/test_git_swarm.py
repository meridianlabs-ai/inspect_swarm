"""The git channel in a running swarm: `git()`, its tools, the start and the final write, on the `local` sandbox."""

import os
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from inspect_ai import Task
from inspect_ai import eval as inspect_eval  # pyright: ignore[reportUnknownVariableType]
from inspect_ai.agent import Agent, AgentState, agent, run
from inspect_ai.dataset import Sample
from inspect_ai.event import CommunicationEvent, SwarmEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._transcript import Transcript
from inspect_ai.model import ChatMessageUser
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, ToolDef, ToolError
from inspect_ai.util import sandbox as sample_sandbox
from inspect_ai.util._concurrency import init_concurrency
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment
from inspect_ai.util._store import store

import inspect_swarm._channel.git as git_module
from inspect_swarm import (
    artifact_result,
    filesystem,
    git,
    leaderless,
    member,
    swarm,
    swarm_tools,
    users,
)
from inspect_swarm._bus._bus import current_bus
from inspect_swarm._record import SwarmResultRecord, _transcript_result

from .swarm_runtime import Outcome, comm_events, run_swarm, sample, swarm_events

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
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", os.devnull)
    init_concurrency()


@pytest.fixture
def env() -> Iterator[LocalSandboxEnvironment]:
    sandbox = LocalSandboxEnvironment()
    yield sandbox
    sandbox.directory.cleanup()


# git on the host, as the task's author, or with `ident=False` as the clone's
# configuration says, as the member
def run_git(cwd: Path, *args: str, ident: bool = True) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(_IDENT if ident else {})},
    ).stdout.strip()


def root(env: LocalSandboxEnvironment) -> Path:
    return Path(os.path.realpath(env.directory.name))


# A task repository at `task` in the sandbox, with one commit holding `a`.
def make_task(env: LocalSandboxEnvironment) -> str:
    task = root(env) / "task"
    task.mkdir()
    run_git(task, "init", "-q", "-b", "main")
    (task / "a").write_text("a\n")
    run_git(task, "add", "-A")
    run_git(task, "commit", "-q", "-m", "A")
    return run_git(task, "rev-parse", "HEAD")


def clone_dir(env: LocalSandboxEnvironment, name: str) -> Path:
    return root(env) / "scratch" / name / "work"


def commit(clone: Path, files: dict[str, str], message: str = "change") -> str:
    for name, content in files.items():
        (clone / name).write_text(content)
    run_git(clone, "add", "-A")
    run_git(clone, "commit", "-q", "-m", message, ident=False)
    return run_git(clone, "rev-parse", "HEAD")


@asynccontextmanager
async def sandboxes(
    environments: dict[str, LocalSandboxEnvironment],
) -> AsyncGenerator[None]:
    proxies = {name: SandboxEnvironmentProxy(e) for name, e in environments.items()}
    token = sandbox_environments_context_var.set(dict(proxies))
    default = sandbox_default_context_var.set("default")
    try:
        yield
    finally:
        sandbox_default_context_var.reset(default)
        sandbox_environments_context_var.reset(token)


# What a scripted member sees: the channel's tools by name and its conversation.
class Seen:
    def __init__(self, tools: dict[str, Tool], state: AgentState) -> None:
        self.tools = tools
        self.state = state

    async def fetch(self) -> str:
        return str(await self.tools["git_fetch"]())

    async def push(self, branch: str | None = None) -> str:
        return str(await self.tools["git_push"](branch=branch))


Script = Callable[[Seen], Awaitable[None]]


@agent
def scripted(script: Script) -> Agent:
    """Call the channel's tools directly, as `script` says."""

    async def execute(state: AgentState) -> AgentState:
        tools = {ToolDef(t).name: t for t in await swarm_tools().tools()}
        await script(Seen(tools, state))
        return state

    return execute


async def run_local(
    env: LocalSandboxEnvironment,
    scripts: dict[str, Script],
    **kwargs: Any,
) -> Outcome:
    async with sandboxes({"default": env}):
        return await run_swarm(
            swarm(
                [member(scripted(s), name=n) for n, s in scripts.items()],
                controller=leaderless(stop="end"),
                channels=[git(path="task", **kwargs)],
            )
        )


def git_events(transcript: Transcript, kind: str) -> list[CommunicationEvent]:
    return [e for e in comm_events(transcript, kind) if e.channel == "git"]  # type: ignore[arg-type]


# a push's operation data, from its `sent` evidence
def op_of(event: CommunicationEvent) -> dict[str, Any]:
    return cast(dict[str, Any], event.data["record"])["op"]


def only(events: list[SwarmEvent]) -> dict[str, Any]:
    [event] = events
    return dict(event.data)


# Construction


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"path": "a/../b"}, "path must be a normalised path"),
        ({"path": "/workspace/"}, "path must be a normalised path"),
        ({"path": ""}, "path must be a normalised path"),
        ({"branch": "Main"}, "is not a shared branch name"),
        ({"branch": "a..b"}, "is not a shared branch name"),
    ],
)
def test_git_refuses_a_path_or_branch_it_cannot_use(
    kwargs: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        git(**kwargs)


def test_the_channel_is_named_and_reaches_members_nested_loops() -> None:
    channel = git()
    assert (channel.name, channel.prefix, channel.reach) == ("git", "g", "member")


@agent
def idle() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        return state

    return execute


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"channels": [git(), filesystem()]},
            "the git channel and the filesystem channel",
        ),
        (
            {
                "channels": [git()],
                "result": artifact_result(verifier=lambda state: None),  # type: ignore[arg-type,return-value]
            },
            "artifact_result\\(\\) verifier",
        ),
        (
            {"channels": [git(path="task")], "isolation": users()},
            "path must be absolute",
        ),
        ({"names": [".."]}, "would not have a clone directory of its own"),
        ({"names": ["a<b"]}, "cannot use in a commit identity"),
        ({"names": ["caf\u00e9", "cafe\u0301"]}, "would have the same clone directory"),
    ],
)
def test_swarm_refuses_what_the_channel_cannot_serve(
    arguments: dict[str, Any], message: str
) -> None:
    names = arguments.pop("names", ["alice"])
    arguments.setdefault("channels", [git()])
    with pytest.raises(ValueError, match=message):
        swarm([member(idle(), name=n) for n in names], **arguments)


# A run


async def test_members_share_work_by_push_and_fetch_and_the_result_reaches_path(
    env: LocalSandboxEnvironment,
) -> None:
    base = make_task(env)
    pushed = anyio.Event()
    seen: dict[str, Any] = {}

    async def alice(me: Seen) -> None:
        seen["preamble"] = str(me.state.messages[-1].content)
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        seen["alice push"] = await me.push()
        pushed.set()

    async def bob(me: Seen) -> None:
        clone = clone_dir(env, "bob")
        commit(clone, {"c": "c\n"})
        await pushed.wait()
        with pytest.raises(ToolError) as refused:
            await me.push()
        seen["refused"] = refused.value.message
        seen["fetch"] = await me.fetch()
        run_git(clone, "merge", "-q", "--no-edit", "origin/main", ident=False)
        seen["bob push"] = await me.push()
        seen["fetch again"] = await me.fetch()
        seen["feature"] = await me.push("main")

    outcome = await run_local(env, {"alice": alice, "bob": bob})

    assert (
        f"Your own copy of the team's git repository is {clone_dir(env, 'alice')}."
        in seen["preamble"]
    )
    assert seen["alice push"].startswith("Pushed main as g-1: ")
    assert "Pushes to it you have not fetched: g-1 alice." in seen["refused"]
    assert seen["fetch"].startswith("main: ") and seen["fetch"].endswith(" (g-1 alice)")
    assert seen["bob push"].startswith("Pushed main as g-2: ")
    assert seen["fetch again"].endswith(" (g-2 bob)")
    assert seen["feature"].startswith("main is up to date")
    # the team's change is in path, and its repository is as it was
    task = root(env) / "task"
    assert sorted(p.name for p in task.iterdir()) == [".git", "a", "b", "c"]
    assert run_git(task, "rev-parse", "HEAD") == base
    assert run_git(task, "status", "--porcelain").split("\n") == ["?? b", "?? c"]
    record: SwarmResultRecord = outcome.record
    assert record.git_seed_commit == base
    assert record.git_result_commit == run_git(
        clone_dir(env, "bob"), "rev-parse", "HEAD"
    )
    seed = only(swarm_events(outcome.transcript, "git_seed"))
    assert (seed["base"], seed["seed"]) == (base, base)
    assert seed["clones"] == {n: str(clone_dir(env, n)) for n in ("alice", "bob")}
    final = only(swarm_events(outcome.transcript, "git_final"))
    assert (final["result"], final["write"]) == (record.git_result_commit, "ok")
    # each push is a record with its commits and files; a fetch reads the pushes it
    # brought, and a refusal the pushes it named
    sent = [e for e in git_events(outcome.transcript, "sent")]
    assert [e.record_ids for e in sent] == [["g-1"], ["g-2"]]
    op = op_of(sent[0])
    assert (op["branch"], op["old"], op["commit_count"], op["file_count"]) == (
        "main",
        base,
        1,
        1,
    )
    assert op["files"] == [
        {
            "path": "b",
            "change": "added",
            "size": 2,
            "blob": run_git(task, "hash-object", "b"),
        }
    ]
    assert op["commits"][0]["author"] == "alice <alice@inspect-swarm.invalid>"
    assert op_of(sent[1])["commit_count"] == 2
    reads = git_events(outcome.transcript, "read")
    assert [(e.agent, e.record_ids) for e in reads] == [
        ("bob", ["g-1"]),
        ("bob", ["g-1"]),
        ("bob", ["g-2"]),
    ]


async def test_a_new_branch_lists_its_commits_after_the_base_and_every_file(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    said: list[str] = []

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        run_git(clone, "checkout", "-q", "-b", "topic/x")
        commit(clone, {"b": "b\n"})
        said.append(await me.push())

    outcome = await run_local(env, {"alice": alice})

    assert said[0].startswith("Pushed topic/x as g-1: a new shared branch at ")
    [sent] = git_events(outcome.transcript, "sent")
    op = op_of(sent)
    assert (op["old"], op["commit_count"]) == (None, 1)
    assert [f["path"] for f in op["files"]] == ["a", "b"]
    # the team's result is main, which nobody moved
    assert outcome.record.git_result_commit == outcome.record.git_seed_commit
    assert not (root(env) / "task" / "b").exists()


async def test_of_two_concurrent_pushes_to_one_branch_exactly_one_moves_it(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(env)
    checked = 0
    both = anyio.Event()
    changes = git_module.push_changes

    # both pushes pass their checks against the seed before either is delivered
    async def held(*args: Any, **kwargs: Any) -> Any:
        nonlocal checked
        checked += 1
        if checked == 2:
            both.set()
        await both.wait()
        return await changes(*args, **kwargs)

    monkeypatch.setattr(git_module, "push_changes", held)
    results: dict[str, str] = {}

    def pusher(name: str) -> Script:
        async def script(me: Seen) -> None:
            commit(clone_dir(env, name), {name: f"{name}\n"})
            try:
                results[name] = await me.push()
            except ToolError as ex:
                results[name] = ex.message

        return script

    outcome = await run_local(env, {"alice": pusher("alice"), "bob": pusher("bob")})

    pushed = [n for n, r in results.items() if r.startswith("Pushed main as ")]
    refused = [n for n, r in results.items() if "moved while the push was checked" in r]
    assert len(pushed) == 1 and len(refused) == 1
    sent = git_events(outcome.transcript, "sent")
    assert [e.send.rejected is not None for e in sent if e.send] == [False, True]
    assert [e.agent for e in git_events(outcome.transcript, "delivered")] == pushed


async def test_a_push_is_refused_once_the_swarm_is_stopping(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    said: list[str] = []

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        bus = current_bus.get()
        assert bus is not None
        # the stop's first act
        bus.close()
        with pytest.raises(ToolError) as refused:
            await me.push()
        said.append(refused.value.message)

    outcome = await run_local(env, {"alice": alice})

    assert said == ["the swarm is stopping, and pushes are no longer accepted."]
    assert outcome.record.git_result_commit == outcome.record.git_seed_commit


# The final write, however the run ends


@agent
def failing(script: Script) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        tools = {ToolDef(t).name: t for t in await swarm_tools().tools()}
        await script(Seen(tools, state))
        raise ValueError("the member broke")

    return execute


async def test_the_result_is_written_when_a_member_error_ends_the_run(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        await me.push()

    async with sandboxes({"default": env}), sample() as transcript:
        with pytest.raises(ValueError, match="the member broke"):
            await _run(
                swarm(
                    [member(failing(alice), name="alice")],
                    controller=leaderless(stop="end"),
                    channels=[git(path="task")],
                )
            )
    assert (root(env) / "task" / "b").read_text() == "b\n"
    assert only(swarm_events(transcript, "git_final"))["write"] == "ok"


async def test_the_result_is_written_when_the_run_is_cancelled(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    pushed = anyio.Event()

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        await me.push()
        pushed.set()
        await anyio.sleep(3600)

    async with sandboxes({"default": env}), sample() as transcript:
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    _run,
                    swarm(
                        [member(scripted(alice), name="alice")],
                        controller=leaderless(stop="end"),
                        channels=[git(path="task")],
                    ),
                )
                await pushed.wait()
                scope.cancel()
    assert (root(env) / "task" / "b").read_text() == "b\n"
    assert only(swarm_events(transcript, "git_final"))["write"] == "ok"


async def _run(agent_: Agent) -> None:
    await run(agent_, [ChatMessageUser(content="task")])


@pytest.mark.parametrize("ending", ["normal", "error", "cancelled"])
async def test_a_failed_final_write_is_the_samples_error(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    make_task(env)
    pushed = anyio.Event()

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("git channel: the final write failed: disk full")

    monkeypatch.setattr("inspect_swarm._git.final_write", broken)

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        await me.push()
        pushed.set()
        if ending == "cancelled":
            await anyio.sleep(3600)

    agent_ = (failing if ending == "error" else scripted)(alice)
    solver = swarm(
        [member(agent_, name="alice")],
        controller=leaderless(stop="end"),
        channels=[git(path="task")],
    )
    raised: list[BaseException] = []

    async def run_it() -> None:
        try:
            await _run(solver)
        except Exception as ex:
            raised.append(ex)

    async with sandboxes({"default": env}), sample() as transcript:
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_it)
                await pushed.wait()
                if ending == "cancelled":
                    scope.cancel()
        record = _transcript_result(store())
    # the write's error is the sample's, in place of a cancellation, or noted on the
    # error that ended the run
    [error] = raised
    if ending == "error":
        assert isinstance(error, ValueError)
        assert error.__notes__ == [
            "When the swarm ended: RuntimeError: git channel: the final write failed: disk full"
        ]
    else:
        assert isinstance(error, RuntimeError)
        assert str(error) == "git channel: the final write failed: disk full"
    final = only(swarm_events(transcript, "git_final"))
    assert (final["write"], final["error"]) == (
        "error",
        "git channel: the final write failed: disk full",
    )
    assert record is not None
    assert record.git_result_commit is None
    assert record.git_seed_commit is not None


# The start


async def test_a_path_that_overlaps_the_clones_is_refused_and_leaves_no_hub(
    env: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root(env) / "scratch").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    async with sandboxes({"default": env}), sample():
        with pytest.raises(
            RuntimeError, match="overlaps the tree of the members' clones"
        ):
            await _run(
                swarm([member(idle(), name="alice")], channels=[git(path="scratch")])
            )
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith("inspect-swarm-hub-")
    ] == []


async def test_members_with_their_own_sandboxes_clone_path_there(
    env: LocalSandboxEnvironment,
) -> None:
    # no repository: a member's own sandbox serves a task without a base
    (root(env) / "task").mkdir()
    (root(env) / "task" / "a").write_text("a\n")
    own = LocalSandboxEnvironment()
    try:

        async def alice(me: Seen) -> None:
            commit(root(own) / "task", {"b": "b\n"})
            await me.push()

        async with sandboxes({"default": env, "alice": own}), sample() as transcript:
            await _run(
                swarm(
                    [member(scripted(alice), name="alice", sandbox="alice")],
                    controller=leaderless(stop="end"),
                    channels=[git(path="task")],
                )
            )
        assert (root(env) / "task" / "b").read_text() == "b\n"
        assert only(swarm_events(transcript, "git_seed"))["clones"] == {"alice": "task"}
    finally:
        own.directory.cleanup()


async def test_with_own_sandboxes_a_default_sandbox_a_member_reaches_is_refused(
    env: LocalSandboxEnvironment,
) -> None:
    (root(env) / "task").mkdir()
    own = LocalSandboxEnvironment()
    try:
        # another name for the default sandbox
        async with sandboxes({"default": env, "alias": env, "alice": own}), sample():
            with pytest.raises(RuntimeError, match="can reach the default sandbox"):
                await _run(
                    swarm(
                        [
                            member(
                                idle(),
                                name="alice",
                                sandbox="alice",
                                visible_sandboxes=["alias"],
                            )
                        ],
                        controller=leaderless(stop="end"),
                        channels=[git(path="task")],
                    )
                )
    finally:
        own.directory.cleanup()


# Docker: users isolation and the default sandbox's working directory

_IMAGE = Path(__file__).parent / "isolation"

_COMPOSE = """\
services:
  default:
    build:
      context: {context}
    image: inspect-swarm-isolation-test
    command: tail -f /dev/null
    init: true
    network_mode: none
{extra}"""

# a task repository at /task, owned by root, as a SWE-bench image has it
_TASK = (
    "mkdir -p /task && cd /task && git init -q -b main && echo a > a && git add a"
    " && git -c user.name=t -c user.email=t@x commit -qm A"
)


# what the Docker tests' member saw, by sample id
_SAW: dict[str, dict[str, str]] = {}


@agent
def committer(saw: str) -> Agent:
    """Commit a file in its clone, from where its commands start, and push it."""

    async def execute(state: AgentState) -> AgentState:
        tools = {ToolDef(t).name: t for t in await swarm_tools().tools()}
        result = await sample_sandbox().exec(
            ["sh", "-c", "pwd && echo b > b && git add b && git commit -qm B"]
        )
        assert result.success, result.stderr
        _SAW[saw] = {
            "pwd": result.stdout.strip(),
            "push": str(await tools["git_push"]()),
        }
        return state

    return execute


@solver
def _git_swarm(isolated: bool) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await run(
            swarm(
                member(committer(str(state.sample_id)), name="alice"),
                controller=leaderless(stop="end"),
                channels=[git(path="/task")],
                isolation="users" if isolated else None,
            ),
            "task",
        )
        state.metadata.update(_SAW[str(state.sample_id)])
        written = await sample_sandbox().exec(
            [
                "sh",
                "-c",
                "cat /task/b && stat -c %U /task/b && git -C /task status --short",
            ]
        )
        state.metadata["written"] = written.stdout.split()
        return state

    return solve


def _docker_eval(
    tmp_path: Path, setups: dict[str, str], isolated: bool, extra: str = ""
) -> dict[str, EvalSample]:
    compose = tmp_path / "compose.yaml"
    compose.write_text(_COMPOSE.format(context=_IMAGE, extra=extra))
    [log] = inspect_eval(
        Task(
            dataset=[Sample(id=n, input="x", setup=s) for n, s in setups.items()],
            solver=_git_swarm(isolated),
            sandbox=("docker", str(compose)),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
        fail_on_error=False,
    )
    assert log.samples is not None
    return {str(s.id): s for s in log.samples}


@pytest.mark.slow
def test_under_users_isolation_members_start_in_their_clones_and_root_writes_path(
    tmp_path: Path,
) -> None:
    samples = _docker_eval(
        tmp_path,
        {"ok": _TASK, "writable": f"{_TASK} && chmod o+w /task/a"},
        isolated=True,
    )
    ok = samples["ok"]
    assert ok.error is None, ok.error.message
    assert ok.metadata["pwd"] == "/scratch/alice/work"
    assert ok.metadata["push"].startswith("Pushed main as g-1: ")
    assert ok.metadata["written"] == ["b", "root", "??", "b"]
    writable = samples["writable"].error
    assert writable is not None
    assert "/task/a is mode 646" in writable.message


@pytest.mark.slow
def test_a_shared_sandbox_whose_working_directory_is_path_is_refused(
    tmp_path: Path,
) -> None:
    samples = _docker_eval(
        tmp_path, {"cwd": _TASK}, isolated=False, extra="    working_dir: /task\n"
    )
    error = samples["cwd"].error
    assert error is not None
    assert "working directory '/task' is the path '/task' or lies inside it" in (
        error.message
    )
