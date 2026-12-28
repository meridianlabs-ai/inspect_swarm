import os
import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import anyio
from inspect_ai.tool import Tool, ToolDef, ToolError, ToolParams
from inspect_ai.util import SandboxEnvironment
from inspect_ai.util._sandbox._privileged import privileged_shell
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,  # pyright: ignore[reportPrivateUsage]
    sandbox_environments_context_var,  # pyright: ignore[reportPrivateUsage]
)
from inspect_ai.util._sandbox.docker.docker import (  # pyright: ignore[reportMissingTypeStubs]
    DockerSandboxEnvironment,
)
from inspect_ai.util._sandbox.environment import SandboxUserUnsupportedError
from inspect_ai.util._sandbox.identity import sandbox_file_user_params
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment
from pydantic import JsonValue

from .._bus._record import Draft, Record, thaw_json
from .._controller._controller import MemberInfo
from .._git import (
    GitTarget,
    Hub,
    _folded,  # pyright: ignore[reportPrivateUsage]
    branch_name_error,
    check_host_git,
    check_sandbox_git,
    fetch,
    make_clone,
    push_changes,
    receive_push,
    seed_hub,
)
from .._isolation import (
    IsolationSetup,
    UserIsolation,
    _is_local,  # pyright: ignore[reportPrivateUsage]
    _nested,  # pyright: ignore[reportPrivateUsage]
    _provider,  # pyright: ignore[reportPrivateUsage]
    check_git_path,
    member_home,
)
from ._channel import Channel, ChannelRun, ChannelState, swarm_channel
from .filesystem import (
    _SCRATCH,  # pyright: ignore[reportPrivateUsage]
    _inside,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from .._bus._bus import SwarmBus

CHANNEL = "git"

# the most commits and files a push's evidence lists, beside their full counts
_MAX_LISTED = 100

# the length of a commit id as tool results show it
_SHORT = 7

_FETCH = (
    "Bring every branch of the team's shared repository into your clone as origin/<branch>. "
    "Changes only the origin/* refs and the objects your clone holds, never your own branches or files. "
    "Returns one line per shared branch that moved since your last fetch, with the pushes that moved it."
)

_PUSH = (
    "Send a branch of your clone to the shared repository's branch of the same name. "
    "The push must fast-forward the shared branch. If another member pushed to it first, the push is refused: "
    "call git_fetch, merge or rebase onto origin/<branch>, resolve any conflicts, commit and push again. "
    "Returns the push's id and the branch's new tip."
)


# git_push's signature, reflected once for its parameters, as messages' send_message is
async def _git_push(branch: str | None = None) -> str:
    """Push a branch.

    Args:
        branch: The local branch to push. By default, the branch checked out in your clone.
    """
    ...


_PUSH_PARAMETERS = ToolDef(_git_push, description=_PUSH).parameters


class GitChannel(Channel):
    name = CHANNEL
    prefix = "g"
    # nested loops given swarm_tools() fetch and push as the member
    reach = "member"

    def __init__(self, path: str, branch: str) -> None:
        self.path = path
        self.branch = branch

    def check(self, roster: Sequence[MemberInfo]) -> None:
        folded: dict[str, str] = {}
        for info in roster:
            if info.name in (".", ".."):
                raise ValueError(
                    f"git(): member {info.name!r} would not have a clone directory of its own. Give the member another name with member(..., name=...)."
                )
            if any(c in info.name for c in "<>\n\0"):
                raise ValueError(
                    f"git(): member {info.name!r} has a name git cannot use in a commit identity (it holds '<', '>', a line break or a NUL). Give the member another name with member(..., name=...)."
                )
            other = folded.setdefault(_folded(info.name), info.name)
            if other != info.name:
                raise ValueError(
                    f"git(): members {other!r} and {info.name!r} would have the same clone directory on a file system that ignores letter case or Unicode normalization. Give the members names that differ in more than that with member(..., name=...)."
                )

    def open(self, run: ChannelRun) -> ChannelState | None:
        return GitState(run)

    # the text is the clone's, which the swarm gives with member_instructions()
    def instructions(self, member: MemberInfo) -> str | None:
        return None

    # the member's paragraph of the preamble, naming its clone
    def member_instructions(self, clone: str, *, cwd: bool) -> str:
        start = (
            "Your commands start in it. " if cwd else "Change into it before you work. "
        )
        return (
            f"Your own copy of the team's git repository is {clone}. Work there with the git command line: commit, branch, merge and rebase as usual. {start}"
            "Its remote, origin, is reached only with the git_fetch and git_push tools; git fetch, git pull and git push from the command line fail. "
            "Nothing moves between members until one pushes and another fetches, so call git_fetch before you start and often after. "
            "A push must fast-forward the shared branch: when one is refused, call git_fetch, merge or rebase onto origin/<branch>, resolve any conflicts, commit and push again. "
            "Pushes are accepted only while the swarm runs and are refused once it begins to stop, so push finished work as you go rather than at the end. "
            f"The team's result is the branch {self.branch} on the shared repository when the swarm ends; other branches can share work in progress. "
            "Shared branch names use only a-z, 0-9, '.', '_', '-' and '/'. "
            "Keep build outputs and dependencies out of commits (list them in .gitignore), since a push must fit the sandbox's transfer limit."
        )


@swarm_channel
def git(path: str = "/workspace", branch: str = "main") -> Channel:
    """A git repository the members share by pushing and fetching.

    Each member works in a git clone of its own with the git command line, and shares work through one shared repository that the swarm keeps outside every sandbox. Members get two tools: `git_fetch` brings every shared branch into the clone as `origin/<branch>`, and `git_push` sends one branch to the shared branch of the same name. A push must fast-forward the shared branch; when another member pushed first, it is refused, and the member fetches, merges or rebases, resolves conflicts and pushes again. The swarm never merges and never writes a clone after making it.

    The shared repository starts from `path` in the sample's default sandbox. When `path` is a git repository with a commit checked out, that commit and its history are kept, and members' clones read the task's history. When every member has ended, the files where the tip of `branch` differs from that start are written into `path`, and everything else there, its `.git` included, is left as it was.

    Each push is a record on the swarm's bus (`g-1`, `g-2`, ...) that names its member, branch, commits and files; each fetch is a read of the pushes it brought. Pushes are refused once the swarm begins to stop.

    Clones are at `/scratch/<member>/work` in a shared sandbox, at `<home>/work` under users isolation (where members also start in them), at `path` in a member's own sandbox, and at `scratch/<member>/work` in the `local` sandbox's sample directory. A task with a base commit needs a shared sandbox: with a sandbox per member, the clone directory at `path` must have no `.git`. The host and every sandbox the channel uses need git 2.34 or later.

    When the swarm starts, it raises `RuntimeError` for a layout the channel cannot serve, among them: a `path` that overlaps the clones, or that holds the sandbox's working directory (members start there without isolation); with a sandbox per member, a provider other than `local` and Docker, a default sandbox that a member can reach, or a volume shared at `path`; and under users isolation, a default user that is not root, or anything at or below `path` that a member could write.

    A sandbox per member works only with the `local` and Docker providers. The channel finds a volume shared at `path` by its device and inode numbers, which a network volume shared across nodes (as on Kubernetes) does not keep the same on every node. A shared sandbox works with any provider.

    Args:
        path: A normalised directory in the sample's default sandbox: it seeds the shared repository and receives the team's result.
        branch: The shared branch whose tip is the team's result, and the branch each clone starts on. Use only `a-z`, `0-9`, `.`, `_`, `-` and `/`.

    Returns:
        The channel.

    Raises:
        ValueError: If `path` is not a normalised path, starts with `//` or holds a NUL, or `branch` is not a name the channel accepts for a shared branch.
    """
    if (
        not isinstance(cast(object, path), str)
        or not path
        or "\0" in path
        or posixpath.normpath(path) != path
        or path.startswith("//")
    ):
        raise ValueError(
            f"git(): path must be a normalised path without a double leading slash or a NUL, got {path!r}."
        )
    error = (
        branch_name_error(branch, ())
        if isinstance(cast(object, branch), str)
        else repr(branch)
    )
    if error is not None:
        raise ValueError(f"git(): branch: {error}")
    return GitChannel(path, branch)


# Where a member's clone is: the sandbox, by name, the directory as the channel makes
# it, the path the member is told, and whether it is in the default sandbox beside
# `path`, whose repository it reads (False in a member's own sandbox).
@dataclass(frozen=True)
class ClonePlace:
    sandbox: str
    dir: str
    told: str
    shared: bool


# The shared repository of one run and each member's clone, from start_git().
@dataclass(frozen=True)
class GitStart:
    hub: Hub
    clones: dict[str, GitTarget]
    told: dict[str, str]


# Each member's clone, by member name, given each member's own sandbox name (None for
# the sample's default) and users isolation. Called when the swarm runs, since a clone
# in the local sandbox lies in its sample directory.
def clone_places(
    channel: GitChannel,
    sandboxes: Mapping[str, str | None],
    isolation: UserIsolation | None,
) -> dict[str, ClonePlace]:
    default_name, default = _default_sandbox()
    places: dict[str, ClonePlace] = {}
    for name, own in sandboxes.items():
        if own is not None:
            places[name] = ClonePlace(own, channel.path, channel.path, shared=False)
            continue
        if isolation is not None:
            clone = posixpath.join(member_home(isolation, name), "work")
            places[name] = ClonePlace(default_name, clone, clone, shared=True)
            continue
        clone = posixpath.join(_SCRATCH.format(member=name), "work")
        if _is_local(default):
            # relative, in the sample's directory, where the member is told its full path
            clone = clone.lstrip("/")
            root = os.path.realpath(
                default.as_type(LocalSandboxEnvironment).directory.name
            )
            places[name] = ClonePlace(
                default_name, clone, os.path.join(root, clone), shared=True
            )
            continue
        places[name] = ClonePlace(default_name, clone, clone, shared=True)
    return places


# The swarm's start for the channel, before the controller and after users isolation's
# setup: refuses a host, sandbox or layout the channel cannot serve, seeds the hub from
# `path` in the default sandbox and makes every member's clone. Raises RuntimeError,
# naming the sandbox or path, when it refuses; the hub is removed then.
async def start_git(
    channel: GitChannel,
    places: Mapping[str, ClonePlace],
    visible: Mapping[str, Sequence[str]],
    isolation: IsolationSetup | None,
) -> GitStart:
    environments = sandbox_environments_context_var.get(None) or {}
    default_name, default = _default_sandbox()
    await check_host_git()
    own = any(not place.shared for place in places.values())
    if isolation is not None and _provider(isolation.environment) is not _provider(
        default
    ):
        raise RuntimeError(
            f"git channel: users isolation is set up in sandbox {isolation.sandbox!r}, and the channel needs it in the default sandbox {default_name!r}, which holds the path {channel.path!r}. Use users(sandbox='default')."
        )
    if own:
        # the storage check compares device and inode numbers, which a network volume
        # shared across nodes does not keep
        for name in dict.fromkeys(
            [default_name, *(p.sandbox for p in places.values())]
        ):
            env = environments[name]
            if not _is_local(env) and not isinstance(
                _provider(env), DockerSandboxEnvironment
            ):
                raise RuntimeError(
                    f"git channel: with a sandbox per member, the channel works only with the local and docker sandboxes, and sandbox {name!r} is {type(_provider(env)).__name__}. The channel finds a volume shared at {channel.path!r} by its device and inode numbers, which a network volume shared across nodes does not keep. Give the members one shared sandbox."
                )
        # path there must be the task's repository and never a member's clone
        for member, place in places.items():
            for name in (place.sandbox, *visible.get(member, ())):
                if _provider(environments[name]) is _provider(default):
                    raise RuntimeError(
                        f"git channel: member {member!r} can reach the default sandbox {default_name!r} as {name!r}, and with a sandbox per member the default sandbox must be a service of its own that no member uses, since the team's result is written there. Give the sample a default sandbox that no member names."
                    )
    await check_sandbox_git(default, default_name, default=True)
    users = {} if isolation is None else isolation.identities
    # git as each member runs it, once per sandbox and user
    checked: set[tuple[str, str | None]] = set()
    for member, place in places.items():
        user = users[member].user if member in users else None
        if (place.sandbox, user) in checked:
            continue
        checked.add((place.sandbox, user))
        env = environments[place.sandbox]
        try:
            # a push reads its transfer as the member's user
            sandbox_file_user_params(env, "read_file", user)
        except SandboxUserUnsupportedError as ex:
            raise RuntimeError(
                f"git channel: sandbox {place.sandbox!r} cannot read a file as a member's user, which every push needs: {ex}"
            ) from ex
        await check_sandbox_git(env, place.sandbox, user)
    if isolation is not None:
        await check_git_path(default, channel.path)
    hub = await seed_hub(default, channel.path, channel.branch)
    try:
        if own:
            await _check_storage(channel.path, default_name, places, environments)
        else:
            await _check_shared(channel, hub, places, isolation)
        clones: dict[str, GitTarget] = {}
        for member, place in places.items():
            target = GitTarget(
                environments[place.sandbox],
                place.dir,
                users[member].user if member in users else None,
            )
            await make_clone(
                hub,
                target,
                source=channel.path if place.shared else None,
                member=member,
                tips=hub.initial_tips(),
                sandbox_name=place.sandbox,
            )
            clones[member] = target
    except BaseException:
        hub.close()
        raise
    return GitStart(hub, clones, {m: p.told for m, p in places.items()})


# A shell function that sets $d to the nearest directory at or above $1 that exists, and
# $s to the rest of $1 below it ('' when $1 is a directory).
# A symbolic link that leads to no directory is refused: a clone made through it would
# be made where it leads. A relative $1 is taken as ./$1, so that cd never reads a
# leading '-' as an option or as the last directory.
_NEAREST = r"""
nearest() {
  case $1 in /*) d=$1 ;; *) d=./$1 ;; esac
  s=
  while [ ! -d "$d" ]; do
    if [ -L "$d" ]; then
      printf '%s is a symbolic link that leads to no directory\n' "$d" >&2
      return 1
    fi
    s=/${d##*/}$s; d=$(dirname -- "$d")
  done
}
"""

# Prints, each ended by a NUL, the default sandbox's working directory and then each
# argument's physical path, symbolic links resolved in the part that exists.
_RESOLVE = (
    _NEAREST
    + r"""
here=$(pwd -P) || exit 1
printf '%s\0' "$here"
for p; do
  nearest "$p" || exit 1
  r=$(cd -P -- "$d" && pwd -P) || exit 1
  printf '%s%s\0' "${r%/}" "$s"
done
"""
)


# In a shared sandbox: refuses a task directory that is, contains or lies inside the
# clones' tree, a clone or a read-write share, each compared by its physical path, and,
# without isolation, a sandbox whose working directory, where members start, is the
# task directory or lies inside it.
async def _check_shared(
    channel: GitChannel,
    hub: Hub,
    places: Mapping[str, ClonePlace],
    isolation: IsolationSetup | None,
) -> None:
    # each clone is <tree>/<member>/work
    clones = {place.dir: "a member's clone" for place in places.values()}
    trees = {
        posixpath.normpath(
            posixpath.join(place.dir, "..", "..")
        ): "the tree of the members' clones"
        for place in places.values()
    }
    given = [channel.path, *trees, *clones]
    result = await privileged_shell(hub.sandbox, _RESOLVE, *given, user=None)
    if not result.success:
        raise RuntimeError(
            f"git channel: could not resolve the paths in the default sandbox: {result.stderr.strip()}"
        )
    cwd, task, *resolved = [p or "/" for p in result.stdout.split("\0")[:-1]]
    real = dict(zip(given[1:], resolved, strict=True))
    trees = {real[tree]: what for tree, what in [*trees.items(), *clones.items()]}
    if isolation is not None:
        trees.update(
            {
                r.path: "a read-write share"
                for r in isolation.census_roots
                if r.kind == "share"
            }
        )
    for tree, what in trees.items():
        if _nested(task, tree):
            raise RuntimeError(
                f"git channel: the path {channel.path!r} ({task!r} in the default sandbox) overlaps {what}, {tree!r}, and the task's directory must be apart from them. Give git(path=...) a directory outside it."
            )
    if isolation is None and (cwd == task or _inside(cwd, task)):
        raise RuntimeError(
            f"git channel: the default sandbox's working directory {cwd!r} is the path {channel.path!r} or lies inside it, and members start there, so a member that forgot to change into its clone would change the task's files directly. Give the sandbox another working directory."
        )


# With a sandbox per member: refuses `path` where two sandboxes the channel uses share
# its storage (a volume mounted at `path` in both, or above it), found by the device and
# inode of the nearest directory at or above it that exists, and the rest of the path.
async def _check_storage(
    path: str,
    default_name: str,
    places: Mapping[str, ClonePlace],
    environments: Mapping[str, SandboxEnvironment],
) -> None:
    seen: dict[str, str] = {}
    for name in [default_name, *(p.sandbox for p in places.values())]:
        env = environments[name]
        if _is_local(env):
            # each local sandbox's relative path is in its own sample directory
            continue
        result = await privileged_shell(
            env,
            _NEAREST
            + 'nearest "$1" && stat -L -c "%d:%i" -- "$d" && printf "%s\\n" "$s"',
            path,
            user=None,
        )
        if not result.success:
            raise RuntimeError(
                f"git channel: could not inspect {path!r} in sandbox {name!r}: {result.stderr.strip()}"
            )
        identity = result.stdout
        other = seen.setdefault(identity, name)
        if other != name:
            raise RuntimeError(
                f"git channel: {path!r} in sandboxes {other!r} and {name!r} is the same storage (a volume mounted in both?), and the task's directory and each member's clone must be apart. Mount no shared volume at {path!r}."
            )


def _default_sandbox() -> tuple[str, SandboxEnvironment]:
    environments = sandbox_environments_context_var.get(None)
    if not environments:
        raise RuntimeError(
            "git channel: the channel needs a sandbox, and this sample has none."
        )
    name = sandbox_default_context_var.get("default")
    return name, environments[name]


# A push as the channel's state holds it.
@dataclass(frozen=True)
class _Push:
    id: str
    member: str


# admit()'s refusal of a push that does not fast-forward its branch, with the pushes it
# reports, which the tool records as read; the bus raises it as it is
class _Refused(ToolError):
    def __init__(self, message: str, pushes: list[str]) -> None:
        super().__init__(message)
        self.pushes = pushes


# The shared repository's branches in one swarm run: each branch's tip, which only
# apply() moves, and the pushes that moved it, kept on the run's bus. The swarm binds
# the hub and the clones with bind() before any member starts.
class GitState:
    def __init__(self, run: ChannelRun) -> None:
        self._bus = cast("SwarmBus", run.bus)
        self._names = [info.name for info in run.roster]
        self._start: GitStart | None = None
        # branch -> its tip
        self.tips: dict[str, str] = {}
        # branch -> the pushes that moved it, in order
        self._pushes: dict[str, list[_Push]] = {}
        # member -> branch -> how many of the branch's pushes its last fetch brought
        self._fetched: dict[str, dict[str, int]] = {name: {} for name in self._names}
        # member -> branch -> the tip its last fetch brought
        self._seen: dict[str, dict[str, str]] = {name: {} for name in self._names}
        # a member's git tool calls run one at a time, whichever of its loops makes them
        self._locks = {name: anyio.Lock() for name in self._names}
        self._tools = [self._fetch_tool(), self._push_tool()]

    def bind(self, start: GitStart) -> None:
        self._start = start
        self.tips = start.hub.initial_tips()
        for name in self._names:
            self._seen[name] = dict(self.tips)

    def tools(self) -> list[Tool]:
        return list(self._tools)

    def validate(self, record: Record) -> None:
        op = record.op
        if (
            record.kind != "push"
            or record.payload
            or op is None
            or not isinstance(op.get("branch"), str)
            or not isinstance(op.get("new"), str)
        ):
            raise ToolError("a git record must be a push with a branch and a tip")

    def admit(self, record: Record) -> None:
        assert record.op is not None
        branch = cast(str, record.op["branch"])
        if self.tips.get(branch) != record.op.get("old") or not record.op.get(
            "fast_forward"
        ):
            # the branch's tip and the pushes the member has not fetched, read together
            pushes = self._pushes.get(branch, [])[
                self._fetched[record.sender].get(branch, 0) :
            ]
            unfetched = (
                f" Pushes to it you have not fetched: {', '.join(f'{p.id} {p.member}' for p in pushes)}."
                if pushes
                else ""
            )
            raise _Refused(
                f"git_push was refused: your {branch} does not fast-forward the shared {branch}, which is at {_short(self.tips[branch])}.{unfetched} "
                f"Call git_fetch, merge or rebase onto origin/{branch}, resolve any conflicts, commit and push again.",
                [p.id for p in pushes],
            )
        error = branch_name_error(branch, self.tips)
        if error is not None:
            raise ToolError(f"{error} Rename the branch and push again.")

    def apply(self, record: Record) -> tuple[list[str], Mapping[str, JsonValue] | None]:
        assert record.op is not None
        branch = cast(str, record.op["branch"])
        self.tips[branch] = cast(str, record.op["new"])
        self._pushes.setdefault(branch, []).append(_Push(record.id, record.sender))
        # the push's operation, for its `delivered` evidence as for its `sent`
        return [], cast(dict[str, JsonValue], thaw_json(record.op))

    # the tools

    def _fetch_tool(self) -> Tool:
        async def execute() -> str:
            """Fetch the shared branches."""
            member, start = self._caller("git_fetch")
            async with self._locks[member]:
                # the tips and pushes as they are now, with no await between
                tips = dict(self.tips)
                counts = {b: len(p) for b, p in self._pushes.items()}
                await fetch(start.hub, start.clones[member], tips)
                lines: list[str] = []
                brought: list[str] = []
                for branch in sorted(tips):
                    old = self._seen[member].get(branch)
                    if old == tips[branch]:
                        continue
                    pushes = self._pushes.get(branch, [])[
                        self._fetched[member].get(branch, 0) : counts.get(branch, 0)
                    ]
                    brought += [p.id for p in pushes]
                    moved = (
                        f"{_short(old)}..{_short(tips[branch])}"
                        if old is not None
                        else f"new at {_short(tips[branch])}"
                    )
                    lines.append(f"{branch}: {moved}{_named(pushes)}")
                self._seen[member] = tips
                self._fetched[member] = counts
            if brought:
                self._bus.read(CHANNEL, brought)
            if not lines:
                return "No shared branch moved since your last fetch."
            return "\n".join(lines)

        return ToolDef(
            execute, name="git_fetch", description=_FETCH, parameters=ToolParams()
        ).as_tool()

    def _push_tool(self) -> Tool:
        async def execute(branch: str | None = None) -> str:
            member, start = self._caller("git_push")
            if self._bus.stopping:
                raise ToolError(
                    "the swarm is stopping, and pushes are no longer accepted."
                )
            async with self._locks[member]:
                # the tips as they are now, for the whole push
                tips = dict(self.tips)
                check = await receive_push(
                    start.hub, start.clones[member], branch, tips
                )
                name = check.branch
                if check.outcome == "up_to_date":
                    return f"{name} is up to date: the shared {name} is already at {_short(check.new)}."
                # a push that does not fast-forward is refused at admission, as one
                # whose branch moved while it was checked
                fast_forward = check.outcome == "update"
                changes = await push_changes(
                    start.hub, check.old, check.new, _MAX_LISTED
                )
                try:
                    delivery = await self._bus.deliver(
                        Draft(
                            CHANNEL,
                            "push",
                            op={
                                "branch": name,
                                "old": check.old,
                                "new": check.new,
                                "fast_forward": fast_forward,
                                **changes,
                            },
                        )
                    )
                except _Refused as refused:
                    if refused.pushes:
                        self._bus.read(CHANNEL, refused.pushes)
                    raise
            record = delivery.record
            if check.old is None:
                return f"Pushed {name} as {record.id}: a new shared branch at {_short(check.new)}."
            return f"Pushed {name} as {record.id}: {_short(check.old)}..{_short(check.new)}."

        return ToolDef(
            execute,
            name="git_push",
            description=_PUSH,
            parameters=_PUSH_PARAMETERS.model_copy(deep=True),
        ).as_tool()

    # the calling member and the run's start
    def _caller(self, tool: str) -> tuple[str, GitStart]:
        context = self._bus.member()
        if context is None:
            raise RuntimeError(
                f"The {tool} tool was called outside a member of its swarm."
            )
        if self._start is None:
            raise RuntimeError(f"The {tool} tool was called before the swarm started.")
        return context.name, self._start


# the git channel's state among a run's open channel states, or None
def git_state(states: Mapping[str, ChannelState]) -> GitState | None:
    return next((s for s in states.values() if isinstance(s, GitState)), None)


def _short(commit: str) -> str:
    return commit[:_SHORT]


def _named(pushes: Sequence[_Push]) -> str:
    if not pushes:
        return ""
    return f" ({', '.join(f'{p.id} {p.member}' for p in pushes)})"
