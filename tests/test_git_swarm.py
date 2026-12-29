"""The git channel in a running swarm: `git()`, its tools, the start and the final write, on the `local` sandbox."""

import contextvars
import dataclasses
import getpass
import os
import shutil
import subprocess
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from inspect_ai import Task
from inspect_ai import eval as inspect_eval  # pyright: ignore[reportUnknownVariableType]
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai._util.registry import (
    create_registry_object,
    registry_info,
    registry_params,
)
from inspect_ai.agent import Agent, AgentState, agent, run
from inspect_ai.dataset import Sample
from inspect_ai.event import CommunicationEvent, SwarmEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._samples import (
    _sample_active,  # pyright: ignore[reportPrivateUsage]
)
from inspect_ai.log._transcript import Transcript
from inspect_ai.model import ChatMessageUser
from inspect_ai.scorer import Score, Scorer, Target, mean, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, ToolDef, ToolError
from inspect_ai.util import (
    LimitExceededError,
    Manual,
    SandboxEnvironment,
    background,
    sample_limits,
)
from inspect_ai.util import sandbox as sample_sandbox
from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer
from inspect_ai.util._checkpoint.config import ResolvedCheckpointConfig
from inspect_ai.util._concurrency import init_concurrency
from inspect_ai.util._limit import first_or_combined_limit
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.environment import SandboxTimeoutError
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._sandbox.identity import sandbox_identity
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment
from inspect_ai.util._store import store

import inspect_swarm._channel.git as git_module
import inspect_swarm._git as git_module_git
import inspect_swarm._isolation as isolation_module
import inspect_swarm._swarm as swarm_module
from inspect_swarm import (
    Budget,
    Share,
    Verdict,
    answer_result,
    artifact_result,
    filesystem,
    git,
    leaderless,
    member,
    messages,
    swarm,
    swarm_result,
    swarm_tools,
    users,
)
from inspect_swarm._bus._bus import current_bus
from inspect_swarm._evidence import LEDGER_KEY
from inspect_swarm._isolation import IsolationSetup, MemberIdentity, UserIsolation
from inspect_swarm._ledger import SwarmLedger
from inspect_swarm._record import SwarmResultRecord, _transcript_result
from inspect_swarm._registry import resolve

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
        ({"path": "//task"}, "without a double leading slash"),
        ({"path": "/ta\0sk"}, "or a NUL"),
        ({"branch": "Main"}, "is not a shared branch name"),
        ({"branch": "a..b"}, "is not a shared branch name"),
    ],
)
def test_git_refuses_a_path_or_branch_it_cannot_use(
    kwargs: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        git(**kwargs)


def test_the_channel_resolves_by_name_and_is_rebuilt_from_its_parameters() -> None:
    channel = resolve("swarm_channel", "git")
    assert isinstance(channel, git_module.GitChannel)
    assert (channel.name, channel.prefix, channel.reach) == ("git", "g", "member")
    assert (channel.path, channel.branch) == ("/workspace", "main")
    configured = git(path="../task", branch="team")
    rebuilt = create_registry_object(
        "swarm_channel", registry_info(configured).name, registry_params(configured)
    )
    assert isinstance(rebuilt, git_module.GitChannel)
    assert (rebuilt.path, rebuilt.branch) == ("../task", "team")


def test_the_preamble_says_where_commands_start_and_names_the_tools() -> None:
    channel = git(branch="team")
    assert isinstance(channel, git_module.GitChannel)
    for cwd, start in [
        (True, "Your commands start in it."),
        (False, "Change into it before you work."),
    ]:
        text = channel.member_instructions("/clone", cwd=cwd)
        assert start in text
        assert "git_fetch" in text and "git_push" in text
        assert "the branch team on the shared repository" in text
        # a moved branch is integrated, a refused name renamed
        assert (
            "If the branch moved, call git_fetch, merge or rebase onto origin/<branch>"
            in text
        )
        assert (
            "If the branch name is refused, rename the branch and push again." in text
        )


@agent
def waiting() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        return state

    return execute


def test_swarm_takes_the_channel_beside_messages_and_an_unverified_artifact() -> None:
    swarm(
        [member(waiting(), name="alice")],
        channels=[git(), messages()],
        result=artifact_result(),
    )


# Under users isolation, path is shared read-only once, whether or not the task lists
# it, and the task's own isolation value is left as it was
@pytest.mark.parametrize("listed", [False, True])
async def test_under_users_isolation_path_is_one_read_only_share(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    given = users(
        home="/home/{member}",
        shared=[Share(path="/task", access="ro")] if listed else [],
    )
    before = given.model_dump()
    seen: list[UserIsolation] = []
    preambles: list[str] = []
    told = swarm_module.isolation_preamble

    def telling(isolation: UserIsolation, name: str) -> str:
        preambles.append(told(isolation, name))
        return preambles[-1]

    async def setup(isolation: UserIsolation, names: list[str]) -> Any:
        seen.append(isolation)
        raise RuntimeError("setup reached")

    monkeypatch.setattr(swarm_module, "isolation_preamble", telling)
    monkeypatch.setattr(swarm_module, "setup_isolation", setup)
    async with sandboxes({"default": env}), sample():
        with pytest.raises(RuntimeError, match="setup reached"):
            await _run(
                swarm(
                    [member(waiting(), name="alice")],
                    channels=[git(path="/task")],
                    isolation=given,
                )
            )
    [isolation] = seen
    assert isolation.shared == (Share(path="/task", access="ro"),)
    [text] = preambles
    assert text.count("/task") == 1
    assert "Shared with all members: /task (read only)." in text
    assert given.model_dump() == before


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
        # what users isolation's setup changes, at path, inside it or holding it
        *(
            (
                {
                    "channels": [git(path=path)],
                    "isolation": users(shared=[Share(path=share, access="rw")]),
                },
                f"overlaps the read-write share '{share}'",
            )
            for path, share in [
                ("/work", "/work"),
                ("/work", "/work/notes"),
                ("/work/task", "/work"),
            ]
        ),
        *(
            (
                {"channels": [git(path=path)], "isolation": users(shared=[])},
                "overlaps the members' homes' parent '/scratch'",
            )
            for path in ["/scratch", "/scratch/task", "/"]
        ),
        # path is a read-only share, under isolation's rules for shares
        (
            {"channels": [git(path="/tmp/task")], "isolation": users(shared=[])},
            "the share '/tmp/task' overlaps '/tmp'",
        ),
        (
            {"channels": [git(path="/ta\tsk")], "isolation": users(shared=[])},
            "shared must be an absolute, normalised path",
        ),
        (
            {"channels": [git(path="/ta\\sk")], "isolation": users(shared=[])},
            "shared must be an absolute, normalised path",
        ),
        (
            {
                "channels": [git(path="/data/task")],
                "isolation": users(shared=[Share(path="/data", access="ro")]),
            },
            "the shares '/data' and '/data/task' overlap",
        ),
        ({"names": [".."]}, "would not have a clone directory of its own"),
        ({"names": ["."]}, "would not have a clone directory of its own"),
        ({"names": ["a<b"]}, "cannot use in a commit identity"),
        ({"names": ["a>b"]}, "cannot use in a commit identity"),
        ({"names": ["a\nb"]}, "cannot use in a commit identity"),
        ({"names": ["a\0b"]}, "cannot use in a commit identity"),
        ({"names": ["caf\u00e9", "cafe\u0301"]}, "would have the same clone directory"),
    ],
)
def test_swarm_refuses_what_the_channel_cannot_serve(
    arguments: dict[str, Any], message: str
) -> None:
    names = arguments.pop("names", ["alice"])
    arguments.setdefault("channels", [git()])
    with pytest.raises(ValueError, match=message):
        swarm([member(waiting(), name=n) for n in names], **arguments)


# A run


async def test_members_share_work_by_push_and_fetch_and_the_result_reaches_path(
    env: LocalSandboxEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = make_task(env)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    pushed = anyio.Event()
    seen: dict[str, Any] = {}

    async def alice(me: Seen) -> None:
        seen["preamble"] = str(me.state.messages[-1].content)
        clone = clone_dir(env, "alice")
        (clone / "b").write_text("b\n")
        run_git(clone, "add", "-A")
        # authored at another time than it is committed
        run_git(
            clone, "commit", "-qm", "B", "--date=2001-02-03T04:05:06+01:00", ident=False
        )
        seen["alice tip"] = run_git(clone, "rev-parse", "HEAD")
        seen["alice push"] = await me.push()
        pushed.set()

    async def bob(me: Seen) -> None:
        clone = clone_dir(env, "bob")
        seen["bob tip"] = commit(clone, {"c": "c\n"})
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
    assert "Change into it before you work." in seen["preamble"]
    assert seen["alice push"].startswith("Pushed main as g-1: ")
    assert "Pushes to it you have not fetched: g-1 alice." in seen["refused"]
    assert seen["fetch"].startswith("main: ") and seen["fetch"].endswith(" (g-1 alice)")
    # the refused push took g-2 at admission
    assert seen["bob push"].startswith("Pushed main as g-3: ")
    assert seen["fetch again"].endswith(" (g-3 bob)")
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
    # the swarm's own events, attributed to no member
    seeds = swarm_events(outcome.transcript, "git_seed")
    assert [e.member for e in seeds] == [None]
    seed = only(seeds)
    assert (seed["base"], seed["seed"]) == (base, base)
    assert seed["clones"] == {n: str(clone_dir(env, n)) for n in ("alice", "bob")}
    final = only(swarm_events(outcome.transcript, "git_final"))
    assert (final["result"], final["write"]) == (record.git_result_commit, "ok")
    # each push is a record with its commits and files; a fetch reads the pushes it
    # brought, and a refusal the pushes it named
    sent = [e for e in git_events(outcome.transcript, "sent")]
    assert [e.record_ids for e in sent] == [["g-1"], ["g-2"], ["g-3"]]
    assert [e.send.rejected is not None for e in sent if e.send] == [False, True, False]
    # a push carries no content, only its operation
    assert [e.send.record.content for e in sent if e.send] == ["", "", ""]
    # the refused push lists what it would have brought, after the tip it diverged from
    refused = op_of(sent[1])
    assert (refused["old"], refused["new"], refused["fast_forward"]) == (
        seen["alice tip"],
        seen["bob tip"],
        False,
    )
    assert [c["id"] for c in refused["commits"]] == [seen["bob tip"]]
    assert [(f["path"], f["change"]) for f in refused["files"]] == [
        ("b", "deleted"),
        ("c", "added"),
    ]
    assert (refused["commit_count"], refused["file_count"]) == (1, 2)
    # each delivery carries the push's operation as its sent evidence does
    delivered = git_events(outcome.transcript, "delivered")
    assert [e.data["result"] for e in delivered] == [op_of(sent[0]), op_of(sent[2])]
    op = op_of(sent[0])
    assert (op["branch"], op["old"], op["new"], op["fast_forward"]) == (
        "main",
        base,
        seen["alice tip"],
        True,
    )
    assert (op["commit_count"], op["file_count"]) == (1, 1)
    assert op["files"] == [
        {
            "path": "b",
            "change": "added",
            "size": 2,
            "blob": run_git(task, "hash-object", "b"),
        }
    ]
    assert op["commits"][0]["author"] == "alice <alice@inspect-swarm.invalid>"
    assert op["commits"][0]["time"] == "2001-02-03T04:05:06+01:00"
    assert op_of(sent[2])["commit_count"] == 2
    reads = git_events(outcome.transcript, "read")
    assert [(e.agent, e.record_ids) for e in reads] == [
        ("bob", ["g-1"]),
        ("bob", ["g-1"]),
        ("bob", ["g-3"]),
    ]
    # the run removed its shared repository
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith("inspect-swarm-hub-")
    ] == []


async def test_a_new_branch_lists_its_commits_after_the_base_and_every_file(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    said: list[str] = []

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        run_git(clone, "checkout", "-q", "-b", "topic/x")
        commit(clone, {"b": "b\n"})
        # the branch named, not the one checked out
        run_git(clone, "checkout", "-q", "main")
        said.append(await me.push("topic/x"))

    outcome = await run_local(env, {"alice": alice})

    assert said[0].startswith("Pushed topic/x as g-1: a new shared branch at ")
    [sent] = git_events(outcome.transcript, "sent")
    op = op_of(sent)
    assert (op["old"], op["commit_count"]) == (None, 1)
    assert [f["path"] for f in op["files"]] == ["a", "b"]
    # the team's result is main, which nobody moved
    assert outcome.record.git_result_commit == outcome.record.git_seed_commit
    assert not (root(env) / "task" / "b").exists()
    # a record written without the channel reads its fields as None
    data = outcome.record.model_dump()
    del data["git_seed_commit"], data["git_result_commit"]
    loaded = SwarmResultRecord.model_validate(data)
    assert (loaded.git_seed_commit, loaded.git_result_commit) == (None, None)


async def test_the_seed_holds_the_tasks_uncommitted_changes_over_its_base(
    env: LocalSandboxEnvironment,
) -> None:
    base = make_task(env)
    (root(env) / "task" / "a").write_text("changed\n")
    pushed: list[str] = []

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        pushed.append(commit(clone, {"b": "b\n"}))
        await me.push()

    outcome = await run_local(env, {"alice": alice})

    seed = only(swarm_events(outcome.transcript, "git_seed"))
    assert seed["base"] == base and seed["seed"] not in (base, pushed[0])
    record = outcome.record
    assert (record.git_seed_commit, record.git_result_commit) == (
        seed["seed"],
        pushed[0],
    )
    final = only(swarm_events(outcome.transcript, "git_final"))
    assert final["result"] == pushed[0]
    # the seed is recorded before any member's work
    kinds = [
        e.kind if isinstance(e, SwarmEvent) else "communication"
        for e in outcome.transcript.events
        if isinstance(e, (SwarmEvent, CommunicationEvent))
    ]
    assert kinds.index("git_seed") < kinds.index("communication")


async def test_the_team_branch_is_the_one_git_names(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    seen: dict[str, str] = {}

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        seen["checked out"] = run_git(clone, "branch", "--show-current")
        seen["tip"] = commit(clone, {"b": "b\n"})
        seen["push"] = await me.push()

    outcome = await run_local(env, {"alice": alice}, branch="team")

    assert seen["checked out"] == "team"
    assert seen["push"].startswith("Pushed team as g-1: ")
    assert outcome.record.git_result_commit == seen["tip"]
    assert (root(env) / "task" / "b").read_text() == "b\n"


async def test_a_push_lists_its_first_100_commits_and_files_with_full_counts(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    tips: list[str] = []

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        (clone / "a").unlink()
        for i in range(101):
            tips.append(commit(clone, {f"f{i:03}": f"{i}\n"}))
        await me.push()

    outcome = await run_local(env, {"alice": alice})

    [sent] = git_events(outcome.transcript, "sent")
    op = op_of(sent)
    assert (op["commit_count"], len(op["commits"])) == (101, 100)
    # newest first
    assert [c["id"] for c in op["commits"]] == tips[::-1][:100]
    assert all(c["time"] for c in op["commits"])
    # a's deletion, then the files added, in path order
    assert (op["file_count"], len(op["files"])) == (102, 100)
    assert op["files"][:2] == [
        {"path": "a", "change": "deleted", "size": None, "blob": None},
        {
            "path": "f000",
            "change": "added",
            "size": 2,
            "blob": run_git(clone_dir(env, "alice"), "rev-parse", "HEAD:f000"),
        },
    ]
    assert op["files"][-1]["path"] == "f098"


async def test_a_path_that_is_not_utf8_reads_apart_from_its_escape(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)

    async def alice(me: Seen) -> None:
        clone = clone_dir(env, "alice")
        commit(clone, {os.fsdecode(b"x\xff"): "1\n", "x\\xff": "2\n"})
        await me.push()

    outcome = await run_local(env, {"alice": alice})

    [sent] = git_events(outcome.transcript, "sent")
    assert sorted(f["path"] for f in op_of(sent)["files"]) == [
        "x\\\\xff",
        "x\\xff",
    ]


async def test_a_fetch_reports_every_push_since_the_last_and_then_none(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    pushed = anyio.Event()
    said: list[str] = []

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        await me.push()
        commit(clone_dir(env, "alice"), {"c": "c\n"})
        await me.push()
        pushed.set()

    async def bob(me: Seen) -> None:
        await pushed.wait()
        said.append(await me.fetch())
        said.append(await me.fetch())

    outcome = await run_local(env, {"alice": alice, "bob": bob})

    assert said[0].startswith("main: ") and said[0].endswith(" (g-1 alice, g-2 alice)")
    assert said[1] == "No shared branch moved since your last fetch."
    reads = git_events(outcome.transcript, "read")
    assert [(e.agent, e.record_ids) for e in reads] == [("bob", ["g-1", "g-2"])]


async def test_a_push_whose_file_sizes_git_cannot_give_fails_and_takes_no_id(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(env)
    host_git = git_module_git._host_git  # pyright: ignore[reportPrivateUsage]
    broken = True

    # cat-file answers that the blob is missing, with success
    async def missing(git_dir: Any, *args: str, **kwargs: Any) -> bytes:
        if broken and args[:2] == ("cat-file", "--batch-check=%(objectsize)"):
            return b"0123456789012345678901234567890123456789 missing\n"
        return await host_git(git_dir, *args, **kwargs)

    monkeypatch.setattr(git_module_git, "_host_git", missing)
    said: list[str] = []

    async def alice(me: Seen) -> None:
        nonlocal broken
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        with pytest.raises(ToolError) as failed:
            await me.push()
        said.append(failed.value.message)
        broken = False
        said.append(await me.push())

    outcome = await run_local(env, {"alice": alice})

    assert "did not give the size of every file the push changes" in said[0]
    assert said[1].startswith("Pushed main as g-1: ")
    assert [e.record_ids for e in git_events(outcome.transcript, "sent")] == [["g-1"]]


@pytest.mark.parametrize(
    ("branches", "refusal"),
    [
        # both commit to main
        ({"alice": "main", "bob": "main"}, "does not fast-forward the shared main"),
        # both create a branch at the seed, whose names cannot sit side by side
        ({"alice": "topic", "bob": "topic/sub"}, "cannot sit beside the shared branch"),
    ],
)
async def test_of_two_concurrent_pushes_exactly_one_commits(
    env: LocalSandboxEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    branches: dict[str, str],
    refusal: str,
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
            clone = clone_dir(env, name)
            if branches[name] == "main":
                commit(clone, {name: f"{name}\n"})
            else:
                run_git(clone, "checkout", "-q", "-b", branches[name])
            try:
                results[name] = await me.push()
            except ToolError as ex:
                results[name] = ex.message

        return script

    outcome = await run_local(env, {"alice": pusher("alice"), "bob": pusher("bob")})

    [winner] = [n for n, r in results.items() if r.startswith("Pushed ")]
    [loser] = [n for n, r in results.items() if refusal in r]
    sent = git_events(outcome.transcript, "sent")
    assert [e.send.rejected is not None for e in sent if e.send] == [False, True]
    assert [e.agent for e in git_events(outcome.transcript, "delivered")] == [winner]
    reads = git_events(outcome.transcript, "read")
    if branches[loser] == "main":
        # the refusal names the winning push, which the loser has read
        assert f"Pushes to it you have not fetched: g-1 {winner}." in results[loser]
        assert [(e.agent, e.record_ids, e.data["depends_on"]) for e in reads] == [
            (loser, ["g-1"], ["g-1"])
        ]
    else:
        assert reads == []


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


# A task that kept an ended member's context, so its calls are the member's
@pytest.mark.parametrize(
    ("call", "when"),
    [("fetch", "after"), ("push", "after"), ("fetch", "during"), ("push", "during")],
)
async def test_a_call_for_a_member_that_has_ended_is_refused(
    env: LocalSandboxEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
    when: str,
) -> None:
    make_task(env)
    kept: list[tuple[contextvars.Context, Seen]] = []
    fetching = anyio.Event()
    said: list[str] = []
    # the fetch's transfer, or the check of a push that changes nothing
    step = "fetch" if call == "fetch" else "receive_push"
    transfer = getattr(git_module, step)

    # a transfer or check that ends after alice has
    async def held(*args: Any, **kwargs: Any) -> Any:
        fetching.set()
        bus = current_bus.get()
        assert bus is not None
        while bus.running("alice"):
            await anyio.sleep(0.01)
        return await transfer(*args, **kwargs)

    if when == "during":
        monkeypatch.setattr(git_module, step, held)

    # alice's late push changes nothing: the shared main is already at her tip
    no_op = (call, when) == ("push", "during")

    async def alice(me: Seen) -> None:
        if not no_op:
            commit(clone_dir(env, "alice"), {"a2": "a2\n"})
        kept.append((contextvars.copy_context(), me))
        if when == "during":
            await fetching.wait()

    async def bob(me: Seen) -> None:
        if not no_op:
            commit(clone_dir(env, "bob"), {"c": "c\n"})
            await me.push()
        bus = current_bus.get()
        assert bus is not None
        while not kept or (when == "after" and bus.running("alice")):
            await anyio.sleep(0.01)
        context, alices = kept[0]

        async def late() -> None:
            try:
                said.append(
                    await (alices.fetch() if call == "fetch" else alices.push())
                )
            except ToolError as ex:
                said.append(ex.message)

        async with anyio.create_task_group() as tg:
            context.run(tg.start_soon, late)

    outcome = await run_local(env, {"alice": alice, "bob": bob})

    assert said == ["alice has ended."]
    assert [e.agent for e in git_events(outcome.transcript, "read")] == []
    assert [e.agent for e in git_events(outcome.transcript, "delivered")] == (
        [] if no_op else ["bob"]
    )


@pytest.mark.parametrize("when", ["after", "during"])
async def test_a_push_once_a_member_error_ends_the_run_is_refused(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    make_task(env)
    failed = anyio.Event()
    pushing = anyio.Event()
    said: list[str] = []
    changes = git_module.push_changes

    # a push already past its checks when the error comes
    async def held(*args: Any, **kwargs: Any) -> Any:
        pushing.set()
        await failed.wait()
        await anyio.sleep(0.1)
        return await changes(*args, **kwargs)

    if when == "during":
        monkeypatch.setattr(git_module, "push_changes", held)

    async def alice(me: Seen) -> None:
        if when == "during":
            await pushing.wait()
        failed.set()

    async def bob(me: Seen) -> None:
        commit(clone_dir(env, "bob"), {"c": "c\n"})
        # cleanup that the run's cancellation does not reach
        with anyio.CancelScope(shield=True):
            if when == "after":
                await failed.wait()
                await anyio.sleep(0.1)
            try:
                said.append(await me.push())
            except ToolError as ex:
                said.append(ex.message)

    async with sandboxes({"default": env}), sample():
        with pytest.raises(ValueError, match="the member broke"):
            await _run(
                swarm(
                    [
                        member(failing(alice), name="alice"),
                        member(scripted(bob), name="bob"),
                    ],
                    controller=leaderless(stop="end"),
                    channels=[git(path="task")],
                )
            )
        record = _transcript_result(store())
    assert said == ["the swarm is stopping, and pushes are no longer accepted."]
    assert record is not None
    assert record.git_result_commit == record.git_seed_commit
    assert not (root(env) / "task" / "c").exists()


@agent
def mixed_failing(cleanup: Callable[[], Awaitable[None]]) -> Agent:
    """Start `cleanup` in the background, then raise a cancellation and an error together."""

    async def execute(state: AgentState) -> AgentState:
        background(cleanup)
        caught: list[BaseException] = []
        with anyio.CancelScope() as scope:
            scope.cancel()
            try:
                await anyio.sleep(0)
            except anyio.get_cancelled_exc_class() as ex:
                caught.append(ex)
        assert len(caught) == 1
        raise BaseExceptionGroup("mixed", [*caught, ValueError("the member broke")])

    return execute


# Pushes are refused once the runtime learns of a failure, and a member's error
# grouped with a cancellation reaches it only once the member has unwound, its
# background cleanup included: a peer's push meanwhile changes the result (decision:
# Ransom, 2026-12-28)
async def test_a_push_while_a_members_mixed_error_unwinds_is_accepted(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    unwinding = anyio.Event()
    pushed = anyio.Event()
    said: list[str] = []

    async def cleanup() -> None:
        try:
            await anyio.sleep_forever()
        finally:
            with anyio.CancelScope(shield=True):
                unwinding.set()
                await pushed.wait()

    async def bob(me: Seen) -> None:
        commit(clone_dir(env, "bob"), {"c": "c\n"})
        try:
            await unwinding.wait()
            said.append(await me.push())
        except ToolError as ex:
            said.append(ex.message)
        finally:
            pushed.set()

    raised: list[BaseException] = []
    async with sandboxes({"default": env}), sample():
        try:
            await _run(
                swarm(
                    [
                        member(mixed_failing(cleanup), name="alice"),
                        member(scripted(bob), name="bob"),
                    ],
                    controller=leaderless(stop="end"),
                    channels=[git(path="task")],
                )
            )
        except* ValueError as group:
            raised.append(group)
        record = _transcript_result(store())
    assert len(raised) == 1
    assert [s.split(":")[0] for s in said] == ["Pushed main as g-1"]
    assert record is not None
    assert record.git_result_commit != record.git_seed_commit
    assert (root(env) / "task" / "c").read_text() == "c\n"


@pytest.mark.parametrize("fails", ["verifier", "answer key"])
async def test_a_push_as_the_result_handling_fails_is_refused(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    make_task(env)
    checked = anyio.Event()
    failed = anyio.Event()
    said: list[str] = []
    changes = git_module.push_changes

    # a push past its checks, delivered as soon as the result's handling fails
    async def held(*args: Any, **kwargs: Any) -> Any:
        listed = await changes(*args, **kwargs)
        checked.set()
        await failed.wait()
        return listed

    monkeypatch.setattr(git_module, "push_changes", held)

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        await checked.wait()
        failed.set()
        raise ValueError("the result broke")

    # fails on alice's answer, the first
    def key(text: str) -> str | None:
        if failed.is_set():
            return text
        failed.set()
        raise ValueError("the result broke")

    async def alice(me: Seen) -> None:
        if fails == "answer key":
            # submits once bob's push is past its checks
            await checked.wait()

    async def bob(me: Seen) -> None:
        commit(clone_dir(env, "bob"), {"c": "c\n"})
        with anyio.CancelScope(shield=True):
            try:
                said.append(await me.push())
            except ToolError as ex:
                said.append(ex.message)

    async with sandboxes({"default": env}), sample():
        with pytest.raises(ValueError, match="the result broke"):
            await _run(
                swarm(
                    [
                        member(scripted(alice), name="alice"),
                        member(scripted(bob), name="bob"),
                    ],
                    controller=leaderless(stop="end"),
                    channels=[git(path="task")],
                    result=answer_result(verifier=verifier)
                    if fails == "verifier"
                    else answer_result(answer_key=key),
                )
            )
        record = _transcript_result(store())
    assert said == ["the swarm is stopping, and pushes are no longer accepted."]
    assert record is not None
    assert record.git_result_commit == record.git_seed_commit
    assert not (root(env) / "task" / "c").exists()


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


_WRITE_FAILED = "git channel: the final write failed: disk full"


@pytest.mark.parametrize(
    "ending",
    ["normal", "error", "cancelled", "cleanup error", "cleanup cancellations"],
)
async def test_a_failed_final_write_is_the_samples_error(
    env: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    make_task(env)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    pushed = anyio.Event()

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(_WRITE_FAILED)

    monkeypatch.setattr("inspect_swarm._git.final_write", broken)

    tips: list[str] = []

    async def alice(me: Seen) -> None:
        tips.append(commit(clone_dir(env, "alice"), {"b": "b\n"}))
        await me.push()
        pushed.set()
        if ending == "normal" or ending == "error":
            return
        try:
            await anyio.sleep(3600)
        finally:
            # what the cancellation meets as the member unwinds
            if ending == "cleanup error":
                raise ValueError("the member's cleanup broke")
            if ending == "cleanup cancellations":
                # two cancellations the cleanup caught, raised as a group
                caught: list[BaseException] = []
                for _ in range(2):
                    try:
                        await anyio.sleep(0)
                    except anyio.get_cancelled_exc_class() as ex:
                        caught.append(ex)
                raise BaseExceptionGroup("the cleanup's cancellations", caught)

    agent_ = (failing if ending == "error" else scripted)(alice)
    solver = swarm(
        [member(agent_, name="alice")],
        controller=leaderless(stop="end"),
        channels=[git(path="task")],
    )
    raised: list[BaseException] = []

    async def run_it() -> None:
        # what escapes beside the cancellation, which the scope below takes
        try:
            await _run(solver)
        except* Exception as group:
            if not pushed.is_set():
                raise
            raised.append(group)

    async with sandboxes({"default": env}), sample() as transcript:
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_it)
                await pushed.wait()
                if ending not in ("normal", "error"):
                    scope.cancel()
        record = _transcript_result(store())
    # the write's error is the sample's, in place of a cancellation, or noted on the
    # error Inspect reports from what ended the run
    [error] = raised
    reported = first_or_combined_limit(error)
    if ending in ("error", "cleanup error"):
        assert isinstance(reported, ValueError)
        assert reported.__notes__ == [
            f"When the swarm ended: RuntimeError: {_WRITE_FAILED}"
        ]
    else:
        assert isinstance(reported, RuntimeError)
        assert str(reported) == _WRITE_FAILED
        assert getattr(reported, "__notes__", []) == (
            [] if ending == "normal" else ["The swarm had ended on: a cancellation"]
        )
    # the seed, then the write that was tried, of the pushed tip
    kinds = [e.kind for e in transcript.events if isinstance(e, SwarmEvent)]
    assert [k for k in kinds if k in ("git_seed", "git_final")] == [
        "git_seed",
        "git_final",
    ]
    final = only(swarm_events(transcript, "git_final"))
    assert (final["result"], final["write"], final["error"]) == (
        tips[0],
        "error",
        _WRITE_FAILED,
    )
    assert record is not None
    assert record.git_result_commit is None
    assert record.git_seed_commit is not None
    # the final step did not run, so the answer is the provisional one
    assert record.final.provisional
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith("inspect-swarm-hub-")
    ] == []


# what ends the run, each as a member raises it
_ENDINGS: dict[str, Callable[[], BaseException]] = {
    "terminated": lambda: TerminateSampleError("the operator ended the sample"),
    "timeout": lambda: TimeoutError("a tool's own timeout"),
    "limit": lambda: ExceptionGroup(
        "ended",
        [LimitExceededError("token", value=2, limit=1), ValueError("after it")],
    ),
    "sandbox timeout": lambda: SandboxTimeoutError("the sandbox timed out"),
    "group": lambda: ExceptionGroup(
        "ended", [ValueError("the first"), ValueError("the second")]
    ),
}


@agent
def ending(how: str) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        raise _ENDINGS[how]()

    return execute


@solver
def _ending_swarm(how: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        made = await sample_sandbox().exec(["sh", "-c", _LOCAL_TASK])
        assert made.success, made.stderr
        await run(
            swarm(
                member(ending(how), name="alice"),
                controller=leaderless(stop="end"),
                channels=[git(path="task")],
            ),
            "task",
        )
        return state

    return solve


@scorer(metrics=[mean()])
def _scored() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


_LOCAL_TASK = (
    "mkdir task && cd task && git init -q -b main && echo a > a && git add a"
    " && git -c user.name=t -c user.email=t@x commit -qm A"
)


@pytest.mark.parametrize(
    ("how", "reported"),
    [
        # endings Inspect would score: the write's failure takes their place
        ("terminated", "the final write failed: disk full"),
        ("timeout", "the final write failed: disk full"),
        ("limit", "the final write failed: disk full"),
        # errors it reports as they are, with the write's failure noted
        ("sandbox timeout", "the sandbox timed out"),
        ("group", "the first"),
    ],
)
def test_a_failed_final_write_is_not_scored_after_an_ending_inspect_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, reported: str
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("git channel: the final write failed: disk full")

    monkeypatch.setattr("inspect_swarm._git.final_write", broken)
    [log] = inspect_eval(
        Task(
            dataset=[Sample(input="x")],
            solver=_ending_swarm(how),
            scorer=_scored(),
            sandbox="local",
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
        fail_on_error=False,
    )
    assert log.samples is not None
    [result] = log.samples
    assert result.error is not None
    assert reported in result.error.message
    assert "the final write failed: disk full" in result.error.traceback
    assert not result.scores
    # the final step did not run, so the answer is the provisional one
    record = swarm_result(result)
    assert record is not None and record.final.provisional


# The start


@pytest.mark.parametrize(
    ("path", "what"),
    [
        ("scratch", "a member's clone"),
        ("scratch/alice/input", "the tree of the members' clones"),
    ],
)
async def test_a_path_that_overlaps_the_clones_is_refused_and_leaves_no_hub(
    env: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    what: str,
) -> None:
    (root(env) / path).mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    async with sandboxes({"default": env}), sample():
        with pytest.raises(RuntimeError, match=f"overlaps {what}"):
            await _run(
                swarm([member(waiting(), name="alice")], channels=[git(path=path)])
            )
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith("inspect-swarm-hub-")
    ] == []


# no file and no repository below `top`: a refused start leaves empty directories at
# most, beside the links a test made
def no_files(top: Path) -> bool:
    return all(
        (p.is_dir() or p.is_symlink()) and p.name != ".git" for p in top.rglob("*")
    )


@pytest.mark.parametrize(
    ("link", "target", "path", "refusal"),
    [
        # the clones' tree is a link into the task's directory
        ("scratch", "task/inner", "task", "overlaps a member's clone"),
        # a member's directory is
        ("scratch/alice", "task/inner", "task", "overlaps a member's clone"),
        # a link to nothing, which the clone's directory cannot be made through
        ("scratch/alice", "task/nested", "task", "could not make the directory"),
        ("scratch/alice/work", "task/nested", "task", "could not make the directory"),
        # a path that cd could read as its previous directory
        ("-", "scratch/alice/work", "-", "overlaps a member's clone"),
    ],
)
async def test_a_clone_linked_into_path_is_refused_before_any_clone(
    env: LocalSandboxEnvironment, link: str, target: str, path: str, refusal: str
) -> None:
    make_task(env)
    (root(env) / link).parent.mkdir(parents=True, exist_ok=True)
    (root(env) / link).symlink_to(root(env) / target)
    if target != "task/nested":
        (root(env) / target).mkdir(parents=True)
    async with sandboxes({"default": env}), sample():
        with pytest.raises(RuntimeError, match=refusal):
            await _run(
                swarm([member(waiting(), name="alice")], channels=[git(path=path)])
            )
    # no clone was made, through the link or where it leads
    if target == "task/nested":
        assert not (root(env) / target).exists()
    else:
        assert no_files(root(env) / target)


# A provider that cuts long output, as local exec keeps only its tail
@pytest.mark.parametrize("cut", ["inside the first line", "a line"])
async def test_a_placement_check_cut_short_is_refused_before_any_clone(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    make_task(env)
    shell = git_module.privileged_shell

    async def cutting(*args: Any, **kwargs: Any) -> Any:
        result = await shell(*args, **kwargs)
        if args[1] != git_module._IDENTITIES:  # pyright: ignore[reportPrivateUsage]
            return result
        lines = result.stdout.split("\n")
        if cut == "a line":
            out = "\n".join(lines[:1] + lines[2:])
        else:
            out = result.stdout[len("begin\n") + 3 :]
        return dataclasses.replace(result, stdout=out)

    monkeypatch.setattr(git_module, "privileged_shell", cutting)
    async with sandboxes({"default": env}), sample():
        with pytest.raises(RuntimeError, match="came back incomplete"):
            await _run(
                swarm(
                    [member(waiting(), name="alice"), member(waiting(), name="bob")],
                    channels=[git(path="task")],
                )
            )
    assert no_files(root(env) / "scratch")


# A provider that stalls on a startup check unless given a deadline
@pytest.mark.parametrize(
    ("stalls", "refusal"),
    [
        ("mkdir", "could not make the directory 'task' in sandbox 'default'"),
        ("stat", "could not inspect 'task', .* in sandbox 'default'"),
    ],
)
async def test_a_startup_check_that_stalls_is_bounded_and_leaves_no_hub(
    env: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stalls: str,
    refusal: str,
) -> None:
    make_task(env)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    shell = git_module.privileged_shell

    async def stalling(*args: Any, **kwargs: Any) -> Any:
        # the Git command deadline, which a shorter one would not reach
        if stalls in args[1] and kwargs.get("timeout") == git_module._SANDBOX_TIMEOUT:  # pyright: ignore[reportPrivateUsage]
            raise TimeoutError()
        return await shell(*args, **kwargs)

    monkeypatch.setattr(git_module, "privileged_shell", stalling)
    async with sandboxes({"default": env}), sample():
        with pytest.raises(RuntimeError, match=f"{refusal}: TimeoutError"):
            await _run(
                swarm([member(waiting(), name="alice")], channels=[git(path="task")])
            )
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith("inspect-swarm-hub-")
    ] == []


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_the_isolated_path_scan_is_bounded_and_names_the_path(
    env: LocalSandboxEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    async def failing(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["timeout"] == 300
        raise error("no answer")

    monkeypatch.setattr(isolation_module, "privileged_shell", failing)
    with pytest.raises(
        RuntimeError,
        match=f"could not check 'task' in the default sandbox: {error.__name__}: no answer",
    ):
        await isolation_module.check_git_path(env, "task", 300)


async def test_a_clone_linked_into_another_members_clone_is_refused(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)
    (root(env) / "scratch" / "alice" / "work").mkdir(parents=True)
    (root(env) / "scratch" / "bob").symlink_to(root(env) / "scratch" / "alice" / "work")
    async with sandboxes({"default": env}), sample():
        with pytest.raises(
            RuntimeError,
            match="the clones of members 'alice' and 'bob'.* are one directory or one holds the other",
        ):
            await _run(
                swarm(
                    [member(waiting(), name="alice"), member(waiting(), name="bob")],
                    channels=[git(path="task")],
                )
            )
    assert no_files(root(env) / "scratch")


@pytest.mark.parametrize("cwd", ["task", "task/sub"])
async def test_a_working_directory_an_identity_scope_gives_inside_path_is_refused(
    env: LocalSandboxEnvironment, cwd: str
) -> None:
    make_task(env)
    (root(env) / cwd).mkdir(exist_ok=True)
    # where members' commands start, without users isolation
    async with sandboxes({"default": env}), sample():
        with sandbox_identity(getpass.getuser(), cwd=str(root(env) / cwd)):
            with pytest.raises(
                RuntimeError, match="working directory .* is the path 'task'"
            ):
                await _run(
                    swarm(
                        [member(waiting(), name="alice")], channels=[git(path="task")]
                    )
                )
    assert not clone_dir(env, "alice").exists() or no_files(clone_dir(env, "alice"))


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
        seed = only(swarm_events(transcript, "git_seed"))
        assert (seed["base"], seed["clones"]) == (None, {"alice": "task"})
    finally:
        own.directory.cleanup()


@pytest.mark.parametrize(("sandbox", "visible"), [("alice", ["alias"]), ("alias", [])])
async def test_with_own_sandboxes_a_default_sandbox_a_member_reaches_is_refused(
    env: LocalSandboxEnvironment, sandbox: str, visible: list[str]
) -> None:
    (root(env) / "task").mkdir()
    own = LocalSandboxEnvironment()
    try:
        # another name for the default sandbox, which the member sees or works in
        async with sandboxes({"default": env, "alias": env, "alice": own}), sample():
            with pytest.raises(RuntimeError, match="can reach the default sandbox"):
                await _run(
                    swarm(
                        [
                            member(
                                waiting(),
                                name="alice",
                                sandbox=sandbox,
                                visible_sandboxes=visible,
                            )
                        ],
                        controller=leaderless(stop="end"),
                        channels=[git(path="task")],
                    )
                )
    finally:
        own.directory.cleanup()


# each sandbox's link, and where it leads in a directory both see, as a volume mounted
# in both. The local sandbox refuses a clone outside its sample's directory before the
# comparison, so the comparison alone, on the directories the start makes.
@pytest.mark.parametrize(
    ("path", "default_link", "own_link", "refused"),
    [
        # a link in each to the volume, at path and above it
        ("ws", ("ws", ""), ("ws", ""), True),
        ("ws/task", ("ws", ""), ("ws", ""), True),
        # the volume at path in the default sandbox and above it in the member's
        ("ws/task", ("ws/task", ""), ("ws", ""), True),
        # sibling directories of the volume
        ("ws/task", ("ws", "a"), ("ws", "b"), False),
    ],
)
async def test_with_own_sandboxes_a_path_on_shared_storage_is_refused(
    env: LocalSandboxEnvironment,
    path: str,
    default_link: tuple[str, str],
    own_link: tuple[str, str],
    refused: bool,
) -> None:
    shared = root(env) / "volume"
    shared.mkdir()
    own = LocalSandboxEnvironment()
    try:
        for sandbox, (link, target) in ((env, default_link), (own, own_link)):
            (shared / target).mkdir(exist_ok=True)
            (root(sandbox) / link).parent.mkdir(parents=True, exist_ok=True)
            (root(sandbox) / link).symlink_to(shared / target)
            (root(sandbox) / path).mkdir(parents=True, exist_ok=True)
        channel = cast(git_module.GitChannel, git(path=path))
        places = {"alice": git_module.ClonePlace("alice", path, path, shared=False)}
        check = git_module._check_placement(  # pyright: ignore[reportPrivateUsage]
            channel, "default", places, {"default": env, "alice": own}, None
        )
        if refused:
            with pytest.raises(
                RuntimeError, match="overlaps a member's clone, .* in sandbox 'alice'"
            ):
                await check
        else:
            await check
    finally:
        own.directory.cleanup()


# a link that leads a clone's directory out of the local sandbox's sample directory,
# in the shared sandbox and in a member's own
@pytest.mark.parametrize("own", [False, True])
async def test_a_clone_linked_out_of_the_sample_is_refused_before_its_directory(
    env: LocalSandboxEnvironment, tmp_path: Path, own: bool
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    mine = LocalSandboxEnvironment() if own else env
    try:
        if own:
            path = "ws/task"
            (root(env) / path).mkdir(parents=True)
            (root(mine) / "ws").symlink_to(outside)
        else:
            path = "task"
            make_task(env)
            (root(env) / "scratch").symlink_to(outside)
        environments = {"default": env, "alice": mine} if own else {"default": env}
        async with sandboxes(environments), sample():
            with pytest.raises(
                RuntimeError, match="must be relative and resolve.* inside"
            ):
                await _run(
                    swarm(
                        [
                            member(
                                waiting(),
                                name="alice",
                                sandbox="alice" if own else None,
                            )
                        ],
                        channels=[git(path=path)],
                    )
                )
        assert list(outside.iterdir()) == []
    finally:
        if own:
            mine.directory.cleanup()


# the default sandbox or the member's is neither local nor Docker
@pytest.mark.parametrize("remote", ["default", "alice"])
async def test_with_own_sandboxes_a_provider_other_than_local_or_docker_is_refused(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    (root(env) / "task").mkdir()
    own = LocalSandboxEnvironment()
    try:
        unsupported = env if remote == "default" else own

        def local(sandbox: SandboxEnvironment) -> bool:
            return git_module._provider(sandbox) is not unsupported  # pyright: ignore[reportPrivateUsage]

        monkeypatch.setattr(git_module, "_is_local", local)
        async with sandboxes({"default": env, "alice": own}), sample():
            with pytest.raises(
                RuntimeError,
                match=f"works only with the local and docker sandboxes, and sandbox '{remote}' is LocalSandboxEnvironment",
            ):
                await _run(
                    swarm(
                        [member(waiting(), name="alice", sandbox="alice")],
                        channels=[git(path="task")],
                    )
                )
    finally:
        own.directory.cleanup()


@pytest.mark.parametrize(
    ("missing", "refusal"),
    [
        ("member git", "is version 2.20; it needs git 2.34"),
        ("host git", "git is not installed on the swarm's host"),
        ("sandbox", "this sample has none"),
    ],
)
async def test_what_the_channel_needs_is_checked_before_the_run(
    env: LocalSandboxEnvironment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    refusal: str,
) -> None:
    make_task(env)
    real = shutil.which("git")
    assert real is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if missing == "member git":
        # a git on the image's PATH, ahead of the system's, that is too old; the
        # member-side check runs from /, and everything else uses the real one
        fake = bin_dir / "git"
        fake.write_text(
            "#!/bin/sh\n"
            'if [ "$(pwd)" = / ] && [ "$1" = --version ]; then echo "git version 2.20.0"; exit 0; fi\n'
            f'exec {real} "$@"\n'
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    elif missing == "host git":
        monkeypatch.setenv("PATH", str(bin_dir))
    environments = {} if missing == "sandbox" else {"default": env}
    async with sandboxes(environments), sample() as transcript:
        with pytest.raises(RuntimeError, match=refusal):
            await _run(
                swarm([member(waiting(), name="alice")], channels=[git(path="task")])
            )
        assert _transcript_result(store()) is None
    assert swarm_events(transcript, "git_final") == []
    assert not clone_dir(env, "alice").exists()


async def test_a_checkpointed_sample_is_refused_before_git_needs_a_sandbox() -> None:
    checkpointer = create_checkpointer(
        config=ResolvedCheckpointConfig(trigger=Manual()),
        log_location="",
        sample_id=1,
        epoch=1,
    )
    token = _sample_active.set(cast(Any, SimpleNamespace(checkpointer=checkpointer)))
    try:
        async with sandboxes({}), sample():
            with pytest.raises(PrerequisiteError, match="not supported for swarms"):
                await _run(
                    swarm(
                        [member(waiting(), name="alice")], channels=[git(path="task")]
                    )
                )
    finally:
        _sample_active.reset(token)


async def test_a_member_name_an_earlier_swarm_took_is_refused_before_any_clone(
    env: LocalSandboxEnvironment,
) -> None:
    make_task(env)

    async def alice(me: Seen) -> None:
        commit(clone_dir(env, "alice"), {"b": "b\n"})
        await me.push()

    async with sandboxes({"default": env}), sample():
        await _run(
            swarm(
                [member(scripted(alice), name="alice")],
                controller=leaderless(stop="end"),
                channels=[git(path="task")],
            )
        )
        tip = run_git(clone_dir(env, "alice"), "rev-parse", "HEAD")
        # the first swarm's clone is still there
        with pytest.raises(
            ValueError, match="already has a swarm member named 'alice'"
        ):
            await _run(
                swarm([member(waiting(), name="alice")], channels=[git(path="task")])
            )
    assert run_git(clone_dir(env, "alice"), "rev-parse", "HEAD") == tip


async def test_the_time_cap_is_derived_from_the_time_left_once_the_clones_are_made(
    env: LocalSandboxEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_task(env)
    after: list[float] = []
    real = git_module.start_git

    # a start that takes time
    async def slow(*args: Any, **kwargs: Any) -> Any:
        start = await real(*args, **kwargs)
        await anyio.sleep(0.1)
        after.append(sample_limits().time.usage)
        return start

    monkeypatch.setattr("inspect_swarm._swarm.start_git", slow)
    async with sandboxes({"default": env}):
        await run_swarm(
            swarm([member(waiting(), name="alice")], channels=[git(path="task")]),
            time=60,
        )
    [used] = after
    cap = SwarmLedger.model_validate(store().get(LEDGER_KEY)).caps["time"]
    assert cap is not None and cap <= 60 * (1 - Budget().reserve) - used


# a provider whose file calls take no user
class _CommandsOnly(LocalSandboxEnvironment):
    async def read_file(self, file: str, text: bool = True) -> Any:  # type: ignore[override]
        return await super().read_file(file, text)  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("where", ["default", "another"])
async def test_under_users_isolation_a_sandbox_the_channel_cannot_drive_is_refused(
    where: str,
) -> None:
    default = _CommandsOnly()
    other = LocalSandboxEnvironment()
    try:
        async with sandboxes({"default": default, "another": other}):
            proxies = sandbox_environments_context_var.get()
            isolation = IsolationSetup(
                environment=proxies[where],
                sandbox=where,
                identities={
                    "alice": MemberIdentity("swarm-alice", 1001, "/home/a", where)
                },
                census_roots=[],
                census_roots_capped=False,
            )
            places = {
                "alice": git_module.ClonePlace(
                    "default", "/home/a/work", "/home/a/work", shared=True
                )
            }
            channel = cast(git_module.GitChannel, git(path="/task"))
            message = (
                "cannot read a file as a member's user"
                if where == "default"
                else "the channel needs it in the default sandbox"
            )
            with pytest.raises(RuntimeError, match=message):
                await git_module.start_git(channel, places, {}, isolation)
    finally:
        default.directory.cleanup()
        other.directory.cleanup()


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
    """Read the task, try to write in it, then commit a file in its clone, from where its commands start, and push it."""

    async def execute(state: AgentState) -> AgentState:
        tools = {ToolDef(t).name: t for t in await swarm_tools().tools()}
        result = await sample_sandbox().exec(
            [
                "sh",
                "-c",
                'pwd && echo "$HOME" && cat /task/a'
                " && { touch /task/x 2>/dev/null && echo wrote || echo refused; }"
                " && echo b > b && git add b && git commit -qm B",
            ]
        )
        assert result.success, result.stderr
        pwd, home, read, write = result.stdout.split()
        _SAW[saw] = {
            "pwd": pwd,
            "home": home,
            "read": read,
            "write": write,
            "push": str(await tools["git_push"]()),
        }
        return state

    return execute


# the isolation of an isolated sample, by id, when not users()'s default
_ISOLATION = {"explicit": users(shared=[Share(path="/task", access="ro")])}


# with `user`, the swarm runs in a task's identity scope for that user, which starts
# commands in the member's clone
@solver
def _git_swarm(isolated: bool, user: str | None = None) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        base = await sample_sandbox().exec(["git", "-C", "/task", "rev-parse", "HEAD"])
        state.metadata["base"] = base.stdout.strip()
        with (
            nullcontext()
            if user is None
            else sandbox_identity(user, cwd="/scratch/alice/work")
        ):
            await run(
                swarm(
                    member(committer(str(state.sample_id)), name="alice"),
                    controller=leaderless(stop="end"),
                    channels=[git(path="/task")],
                    isolation=_ISOLATION.get(str(state.sample_id), "users")
                    if isolated
                    else None,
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
    tmp_path: Path,
    setups: dict[str, str],
    isolated: bool,
    extra: str = "",
    user: str | None = None,
) -> dict[str, EvalSample]:
    compose = tmp_path / "compose.yaml"
    compose.write_text(_COMPOSE.format(context=_IMAGE, extra=extra))
    [log] = inspect_eval(
        Task(
            dataset=[Sample(id=n, input="x", setup=s) for n, s in setups.items()],
            solver=_git_swarm(isolated, user),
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
        {
            "ok": _TASK,
            # path listed as a read-only share by the task too
            "explicit": _TASK,
            # a file the image's build user owns, which members can read and not write
            "built": f"{_TASK} && chown 1000:1000 /task/a",
            "writable": f"{_TASK} && chmod o+w /task/a",
            "private": f"{_TASK} && chmod 600 /task/a",
            # an object of the task's history that members cannot read
            "unreadable": f"{_TASK} && chmod 600 $(find /task/.git/objects -type f | head -n 1)",
            # history kept in another store, which the share's checks cannot see
            "alternates": f"{_TASK} && echo /elsewhere > /task/.git/objects/info/alternates",
            "linked": f"{_TASK} && mkdir -p /elsewhere && mv /task/.git/objects/pack /elsewhere/ && ln -s /elsewhere/pack /task/.git/objects/pack",
        },
        isolated=True,
    )
    for name in ["ok", "explicit", "built"]:
        ok = samples[name]
        assert ok.error is None, ok.error.message
        # the member starts in its clone, inside its home, reads the task and cannot
        # write in it
        assert (ok.metadata["pwd"], ok.metadata["home"]) == (
            "/scratch/alice/work",
            "/scratch/alice",
        )
        assert (ok.metadata["read"], ok.metadata["write"]) == ("a", "refused")
        assert ok.metadata["push"].startswith("Pushed main as g-1: ")
        # root writes the result
        assert ok.metadata["written"] == ["b", "root", "??", "b"]
    for name, why in [
        ("writable", "/task/a is writable by others (mode 646)"),
        ("private", "/task/a is not readable by others (mode 600)"),
        ("unreadable", "is not readable by others (mode 600)"),
    ]:
        error = samples[name].error
        assert error is not None
        assert "the read-only shared directory /task" in error.message
        assert why in error.message
    unreadable = samples["unreadable"].error
    assert unreadable is not None
    assert "/task/.git/objects/" in unreadable.message
    for name, why in [
        ("alternates", "/task/.git/objects/info/alternates borrows objects"),
        ("linked", "/task/.git/objects/pack is a symbolic link"),
    ]:
        error = samples[name].error
        assert error is not None
        assert "the task's history must be stored in /task/.git/objects itself" in (
            error.message
        )
        assert why in error.message


@pytest.mark.slow
def test_under_users_isolation_a_mount_inside_path_is_refused(tmp_path: Path) -> None:
    samples = _docker_eval(
        tmp_path,
        {"mount": _TASK},
        isolated=True,
        extra="    tmpfs:\n      - /task/mnt\n",
    )
    error = samples["mount"].error
    assert error is not None
    assert "does not support a mount inside the shared directory /task" in (
        error.message
    )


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


@pytest.mark.slow
def test_a_task_identity_makes_and_owns_the_clones(tmp_path: Path) -> None:
    # the sandbox's default user is root, the task's identity is nobody, and nobody can
    # write the clones' tree; the task's tree differs from its base
    samples = _docker_eval(
        tmp_path,
        {"identity": f"{_TASK} && mkdir -m 1777 /scratch && echo changed > /task/a"},
        isolated=False,
        user="nobody",
    )
    sample_ = samples["identity"]
    assert sample_.error is None, sample_.error.message
    assert sample_.metadata["pwd"] == "/scratch/alice/work"
    push = sample_.metadata["push"]
    assert push.startswith("Pushed main as g-1: ")
    assert sample_.metadata["written"] == ["b", "root", "M", "a", "??", "b"]
    # the saved record: the seed holds the change over the base, and the result is the
    # pushed tip
    old, new = push.removeprefix("Pushed main as g-1: ").rstrip(".").split("..")
    record = swarm_result(sample_)
    assert record is not None
    assert record.git_seed_commit is not None and record.git_result_commit is not None
    assert record.git_seed_commit.startswith(old)
    assert record.git_result_commit.startswith(new)
    assert sample_.metadata["base"] not in (
        record.git_seed_commit,
        record.git_result_commit,
    )
    [final] = [
        e for e in sample_.events if isinstance(e, SwarmEvent) and e.kind == "git_final"
    ]
    assert final.member is None
    assert final.data["write"] == "ok"
