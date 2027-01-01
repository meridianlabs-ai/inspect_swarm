import os
import posixpath
from collections.abc import Callable, Mapping, Sequence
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
from inspect_ai.util._sandbox.identity import (
    sandbox_file_user_params,
    sandbox_operation_cwd,
    sandbox_operation_user,
)
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment
from pydantic import JsonValue

from .._bus._record import Draft, Record, thaw_json
from .._controller._controller import MemberInfo
from .._git import (
    _SANDBOX_TIMEOUT,  # pyright: ignore[reportPrivateUsage]
    GitTarget,
    Hub,
    _bound,  # pyright: ignore[reportPrivateUsage]
    _folded,  # pyright: ignore[reportPrivateUsage]
    _start_call,  # pyright: ignore[reportPrivateUsage]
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
    _provider,  # pyright: ignore[reportPrivateUsage]
    check_git_path,
    member_home,
)
from ._channel import Channel, ChannelRun, ChannelState, swarm_channel
from .filesystem import _SCRATCH  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from .._bus._bus import SwarmBus

CHANNEL = "git"

# the most commits and files a push's evidence lists, beside their full counts
_MAX_LISTED = 100

# the length of a commit id as tool results show it
_SHORT = 7

_STOPPING = "the swarm is stopping, and pushes are no longer accepted."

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
            "A push must fast-forward the shared branch. If the branch moved, call git_fetch, merge or rebase onto origin/<branch>, resolve any conflicts, commit and push again. If the branch name is refused, rename the branch and push again. "
            "Pushes are accepted only while the swarm runs and are refused once it begins to stop, so push finished work as you go rather than at the end. "
            f"The team's result is the branch {self.branch} on the shared repository when the swarm ends; other branches can share work in progress. "
            "Shared branch names use only a-z, 0-9, '.', '_', '-' and '/'. "
            "Keep build outputs and dependencies out of commits (list them in .gitignore), since a push must fit the sandbox's transfer limit."
        )


@swarm_channel
def git(path: str = "/workspace", branch: str = "main") -> Channel:
    """A git repository the members share by pushing and fetching.

    Each member works in a git clone of its own with the git command line, and shares work through one shared repository that the swarm keeps outside every sandbox. Members get two tools: `git_fetch` brings every shared branch into the clone as `origin/<branch>`, and `git_push` sends one branch to the shared branch of the same name. A push must fast-forward the shared branch; when another member pushed first, it is refused, and the member fetches, merges or rebases, resolves conflicts and pushes again. The swarm never merges. After setup, `git_fetch` updates the clone's `origin/*` refs and object store. It leaves the working tree, index and local branches alone.

    The shared repository starts from `path` in the sample's default sandbox. When `path` is a git repository with a commit checked out, that commit and its history are kept, and members' clones read the task's history. When every member has ended, the swarm writes the changes from the starting tree to the tip of `branch` into `path`. A file can replace a whole directory, including ignored and untracked contents. A file in the way of a new directory is removed. Other files and the task's `.git` stay as they were.

    Each push is a record on the swarm's bus (`g-1`, `g-2`, ...) that names its member, branch, commits and files; each fetch is a read of the pushes it brought. Pushes are refused once the swarm begins to stop, or once it learns that a member failed. While a failing member's error is still unwinding, before the swarm learns of it, another member's push can still change the result.

    Clones are at `/scratch/<member>/work` in a shared sandbox, at `<home>/work` under users isolation (where members also start in them), at `path` in a member's own sandbox, and at `scratch/<member>/work` in the `local` sandbox's sample directory. A task with a base commit needs a shared sandbox: with a sandbox per member, the clone directory at `path` must have no `.git`. The host and every sandbox the channel uses need git 2.34 or later.

    When the swarm starts, it makes `path` and each clone's directory, empty, then compares them by device and inode, so a link, a mount or a shared volume counts as the directory it leads to. It raises `RuntimeError` for a layout the channel cannot serve, among them: a `path` that overlaps a clone, the clones' tree or a read-write share, or that holds the sandbox's working directory (members start there without isolation); two clones that overlap; with a sandbox per member, a provider other than `local` and Docker, or a default sandbox that a member can reach; and under users isolation, a default user that is not root, or history kept outside `path/.git/objects` (a symbolic link there, or an alternates file). The comparison cannot see a subdirectory of one of these directories mounted inside another, so a task must not mount one that way. Under users isolation, `swarm()` raises `ValueError` if the configured path overlaps a read-write share or the directory that holds the members' homes. A visible overlap through a mount or link raises `RuntimeError` at startup. Under users isolation, the swarm shares `path` read-only with all members. The read-only share rules in `users()` apply, including the checks for readability and nested mounts.

    A refused start fails the sample. It can leave changes in the sample's own sandboxes, such as those empty directories or users isolation's setup, which Inspect discards with the sample. It leaves nothing on the host outside the sample's directory.

    A sandbox per member works only with the `local` and Docker providers. Device and inode numbers find a volume shared at `path`, and a network volume shared across nodes (as on Kubernetes) does not keep them the same on every node. A shared sandbox works with any provider.

    Args:
        path: A normalised directory in the sample's default sandbox: it seeds the shared repository and receives the team's result. Under users isolation, `path` must be a valid share path. It can match an existing read-only share exactly but cannot otherwise overlap a share.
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
        await check_git_path(default, channel.path, _SANDBOX_TIMEOUT)
    clones = {
        member: GitTarget(
            environments[place.sandbox],
            place.dir,
            users[member].user if member in users else None,
        )
        for member, place in places.items()
    }
    hub = await seed_hub(default, channel.path, channel.branch)
    try:
        # the task's directory, which the final write would make, and each clone's,
        # empty, so that the check below compares directories that exist; a refused
        # start leaves them, which git ignores
        await _make_directory(
            GitTarget(default, channel.path, None), default_name, clone=False
        )
        for member, target in clones.items():
            await _make_directory(target, places[member].sandbox, clone=True)
        await _check_placement(channel, default_name, places, environments, isolation)
        for member, place in places.items():
            await make_clone(
                hub,
                clones[member],
                source=channel.path if place.shared else None,
                member=member,
                tips=hub.initial_tips(),
                sandbox_name=place.sandbox,
            )
    except BaseException:
        hub.close()
        raise
    return GitStart(hub, clones, {m: p.told for m, p in places.items()})


# Makes the directory, in the local sandbox only once it is confined to the sample's
# directory. A clone's directory is made as the user its commands run as, which an
# identity scope gives when isolation does not; the task's as the sandbox's default.
async def _make_directory(target: GitTarget, sandbox_name: str, clone: bool) -> None:
    _bound(
        target,
        f"git channel: the directory {target.dir!r} in sandbox {sandbox_name!r}",
    )
    result = await _start_call(
        privileged_shell(
            target.sandbox,
            'mkdir -p -- "$1"',
            target.dir,
            user=sandbox_operation_user(target.sandbox, target.user) if clone else None,
            # a relative path lies in the sandbox's working directory
            cwd="/" if target.dir.startswith("/") else None,
            timeout=_SANDBOX_TIMEOUT,
        ),
        f"git channel: could not make the directory {target.dir!r} in sandbox {sandbox_name!r}",
    )
    if not result.success:
        raise RuntimeError(
            f"git channel: could not make the directory {target.dir!r} in sandbox {sandbox_name!r}: {result.stderr.strip()}"
        )


# Prints a line for each argument: the device and inode of its directory and of every
# directory above it up to the root, symbolic links resolved, between `begin` and `end`
# lines, so that output a provider cut short shows. A relative argument lies in the
# working directory.
_IDENTITIES = r"""
ident() { stat -L -c %d:%i -- "$1" 2> /dev/null || stat -L -f %d:%i -- "$1"; }
root=$(ident /) || exit 1
echo begin
for p; do
  case $p in /*) ;; *) p=$PWD/$p ;; esac
  (
    cd -P -- "$p" || exit 1
    while :; do
      i=$(ident .) || exit 1
      printf '%s ' "$i"
      [ "$i" = "$root" ] && break
      cd .. || exit 1
    done
  ) || exit 1
  echo
done
echo end
"""


# A directory the start compares: what it is, the sandbox, its path there, and the
# identities of it and the directories above it.
@dataclass(frozen=True)
class _Placed:
    what: str
    sandbox: str
    path: str
    ids: list[str]

    # whether the two are one directory or one lies inside the other
    def overlaps(self, other: "_Placed") -> bool:
        return self.ids[0] in other.ids or other.ids[0] in self.ids


# Refuses a task directory that is, holds or lies inside a member's clone, the clones'
# tree or a read-write share; two clones of which one is, holds or lies inside the
# other; and, in a shared sandbox without isolation, a working directory where members
# start that is the task directory or lies inside it. Directories are compared by device
# and inode, along the directories above them, so a link, a mount or a volume two
# sandboxes share shows as the one directory it is. Every clone's directory exists.
async def _check_placement(
    channel: GitChannel,
    default_name: str,
    places: Mapping[str, ClonePlace],
    environments: Mapping[str, SandboxEnvironment],
    isolation: IsolationSetup | None,
) -> None:
    default = environments[default_name]
    shared = all(place.shared for place in places.values())
    # what to compare, by sandbox: (what, path)
    wanted: dict[str, list[tuple[str, str]]] = {default_name: [("task", channel.path)]}
    for member, place in places.items():
        wanted.setdefault(place.sandbox, []).append((f"clone:{member}", place.dir))
    if shared:
        # each clone is <tree>/<member>/work
        for place in places.values():
            tree = posixpath.normpath(posixpath.join(place.dir, "..", ".."))
            wanted[default_name].append(("the tree of the members' clones", tree))
        if isolation is not None:
            wanted[default_name] += [
                ("a read-write share", r.path)
                for r in isolation.census_roots
                if r.kind == "share"
            ]
        else:
            # where members start, an identity scope's directory included
            cwd = sandbox_operation_cwd(default, None)
            wanted[default_name].append(("cwd", "." if cwd is None else cwd))
    placed: list[_Placed] = []
    for name, entries in wanted.items():
        entries = list(dict.fromkeys(entries))
        paths = ", ".join(repr(p) for _, p in entries)
        result = await _start_call(
            privileged_shell(
                environments[name],
                _IDENTITIES,
                *(p for _, p in entries),
                user=None,
                timeout=_SANDBOX_TIMEOUT,
            ),
            f"git channel: could not inspect {paths} in sandbox {name!r}",
        )
        if not result.success:
            raise RuntimeError(
                f"git channel: could not inspect {paths} in sandbox {name!r}: {result.stderr.strip()}"
            )
        lines = result.stdout.split("\n")[:-1]
        if (
            lines[:1] != ["begin"]
            or lines[-1:] != ["end"]
            or len(lines) != len(entries) + 2
        ):
            raise RuntimeError(
                f"git channel: the check of {paths} in sandbox {name!r} came back incomplete (the provider may limit command output), so the channel cannot tell whether they overlap."
            )
        placed += [
            _Placed(what, name, path, line.split())
            for (what, path), line in zip(entries, lines[1:-1], strict=True)
        ]
    [task] = [p for p in placed if p.what == "task"]
    clones = [p for p in placed if p.what.startswith("clone:")]
    for other in placed:
        if other.what == "cwd":
            if task.ids[0] in other.ids:
                cwd = other.path
                if cwd == ".":
                    # the sandbox's own, by name for the message
                    here = await _start_call(
                        privileged_shell(
                            default, "pwd -P", user=None, timeout=_SANDBOX_TIMEOUT
                        ),
                        f"git channel: could not read the working directory of sandbox {default_name!r}",
                    )
                    cwd = here.stdout.strip() or cwd
                raise RuntimeError(
                    f"git channel: the default sandbox's working directory {cwd!r} is the path {channel.path!r} or lies inside it, and members start there, so a member that forgot to change into its clone would change the task's files directly. Give the sandbox another working directory."
                )
        elif other is not task and task.overlaps(other):
            what = "a member's clone" if other in clones else other.what
            raise RuntimeError(
                f"git channel: the path {channel.path!r} in sandbox {default_name!r} overlaps {what}, {other.path!r} in sandbox {other.sandbox!r}: they are one directory or one holds the other, through a link, a mount or a volume both sandboxes share. The task's directory must be apart from them. Give git(path=...) another directory."
            )
    for i, a in enumerate(clones):
        for b in clones[i + 1 :]:
            if a.overlaps(b):
                raise RuntimeError(
                    f"git channel: the clones of members {a.what[6:]!r} and {b.what[6:]!r}, {a.path!r} in sandbox {a.sandbox!r} and {b.path!r} in sandbox {b.sandbox!r}, are one directory or one holds the other, through a link, a mount or a volume both sandboxes share. Each member's clone must be its own."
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
        # whether the run still admits pushes: not once a member's error or a
        # cancellation has begun to end it, as well as a stop, which closes the bus
        self._active: Callable[[], bool] = lambda: False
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

    def bind(self, start: GitStart, active: Callable[[], bool]) -> None:
        self._start = start
        self._active = active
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
        if not self._active():
            raise ToolError(_STOPPING)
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
                self._refuse_ended(member)
                # the tips and pushes as they are now, with no await between
                tips = dict(self.tips)
                counts = {b: len(p) for b, p in self._pushes.items()}
                await fetch(start.hub, start.clones[member], tips)
                # a member that ended during the transfer reads nothing
                self._refuse_ended(member)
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
            if self._bus.stopping or not self._active():
                raise ToolError(_STOPPING)
            async with self._locks[member]:
                self._refuse_ended(member)
                # the tips as they are now, for the whole push
                tips = dict(self.tips)
                check = await receive_push(
                    start.hub, start.clones[member], branch, tips
                )
                name = check.branch
                if check.outcome == "up_to_date":
                    # sent nowhere, so the bus's check of the sender does not see it
                    self._refuse_ended(member)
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

    # a call from a member that has ended, queued behind the lock or made from a context
    # the task kept, is refused, as by the other channels
    def _refuse_ended(self, member: str) -> None:
        if not self._bus.running(member):
            raise ToolError(f"{member} has ended.")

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
