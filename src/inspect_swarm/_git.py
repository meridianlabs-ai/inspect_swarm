import math
import os
import posixpath
import re
import shutil
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

import anyio
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment, SandboxEnvironmentLimits
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

from ._channel.filesystem import _inside  # pyright: ignore[reportPrivateUsage]
from ._isolation import (
    _is_local,  # pyright: ignore[reportPrivateUsage]
    _lines,  # pyright: ignore[reportPrivateUsage]
    _message,  # pyright: ignore[reportPrivateUsage]
)

# The shared repository (the hub), the transfers between it and sandboxes, the intake
# of pushes and the final write into the task's directory. The hub is a bare repository
# in the swarm's host process. Commits cross between it and a sandbox as packs, through
# the provider's exec and file calls, bounded by Inspect's sandbox limits. During the
# run the hub has no refs: the caller holds each branch's tip and passes the tips in, so
# that every operation sees the tips the caller has committed, and never a ref write
# racing another.

_T = TypeVar("_T")

# The oldest git these commands run with, on the host and in a sandbox.
MIN_GIT_VERSION = (2, 34)

# A hub branch name: git's branch rules over a small ASCII set, so that two names are
# equal only when identical, whatever the host's filesystem treats as the same.
BRANCH_NAME_MAX = 128
_BRANCH_CHARS = re.compile(r"[a-z0-9._/-]+")

# The URL of each clone's `origin`: a path that does not exist, so that git's own
# error for a CLI fetch, pull or push names it.
ORIGIN_URL = "/inspect-swarm-shared-repository/use-the-git_fetch-and-git_push-tools"

# a commit id: the hub and every repository the channel uses hold SHA-1 objects
_SHA1 = re.compile(r"[0-9a-f]{40}")

# the exit status with which a sandbox script refuses, its refusal on its last line
_REFUSED = 3

# bounds on one host git command and one sandbox command of a transfer
_HOST_TIMEOUT = 300.0
_SANDBOX_TIMEOUT = 300

# a sandbox's temporary directory is removed within this bound, whatever happened
_CLEANUP_TIMEOUT = 30

# the seed commit's author and committer
_SWARM_IDENT = {
    "GIT_AUTHOR_NAME": "inspect_swarm",
    "GIT_AUTHOR_EMAIL": "swarm@inspect-swarm.invalid",
    "GIT_COMMITTER_NAME": "inspect_swarm",
    "GIT_COMMITTER_EMAIL": "swarm@inspect-swarm.invalid",
}


# A repository in a sandbox, and the user that runs git there.
@dataclass(frozen=True)
class GitTarget:
    sandbox: SandboxEnvironment
    dir: str
    user: str | None = None


# A push that passed the intake: the branch, the tip it was checked against (None for
# a new branch) and the member's tip. `update`: the tip fast-forwards the branch or
# creates it; `up_to_date`: the branch already holds the tip; `diverged`: the tip does
# not fast-forward the branch.
@dataclass(frozen=True)
class PushCheck:
    branch: str
    old: str | None
    new: str
    outcome: Literal["update", "up_to_date", "diverged"]


# The shared repository of one swarm run, in a temporary directory of its own: its
# branch (the team's result), base and seed, and the sample's default sandbox and the
# task's directory there, which seeded it and whose repository holds the base's history.
@dataclass
class Hub:
    root: Path
    branch: str
    base: str | None
    seed: str
    sandbox: SandboxEnvironment
    path: str

    @property
    def git_dir(self) -> Path:
        return self.root / "hub.git"

    def initial_tips(self) -> dict[str, str]:
        return {self.branch: self.seed}

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# Why `name` cannot be a hub branch beside `branches`, or None when it can.
def branch_name_error(name: str, branches: Iterable[str]) -> str | None:
    if (
        len(name) > BRANCH_NAME_MAX
        or not _BRANCH_CHARS.fullmatch(name)
        or name.startswith("-")
        or name.endswith(".")
        or ".." in name
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in name.split("/")
        )
    ):
        return (
            f"{name!r} is not a shared branch name: use only a-z, 0-9, '.', '_', '-' and '/', "
            f"at most {BRANCH_NAME_MAX} characters, in a name git accepts for a branch."
        )
    for other in branches:
        if other != name and (
            other.startswith(f"{name}/") or name.startswith(f"{other}/")
        ):
            return f"the branch {name!r} cannot sit beside the shared branch {other!r}, since one name is a directory of the other."
    return None


# Host and sandbox checks


# Refuses a host the hub cannot live on: not Linux or macOS, or without a recent
# enough git.
async def check_host_git() -> None:
    if sys.platform not in ("linux", "darwin"):
        raise RuntimeError(
            f"git channel: the swarm's host must run Linux or macOS, and this one is {sys.platform!r}. On Windows, run the swarm under WSL."
        )
    if shutil.which("git") is None:
        raise RuntimeError("git channel: git is not installed on the swarm's host.")
    _check_version((await _host_git(None, "--version")).decode(), "on the swarm's host")


# Refuses a sandbox the channel uses that has no git, or one older than the minimum.
async def check_sandbox_git(
    sandbox: SandboxEnvironment, name: str, user: str | None = None
) -> None:
    result = await sandbox.exec(
        ["sh", "-c", "command -v git >/dev/null 2>&1 || exit 3; git --version"],
        user=user,
        timeout=_SANDBOX_TIMEOUT,
    )
    if result.returncode == _REFUSED:
        raise RuntimeError(f"git channel: git is not installed in sandbox {name!r}.")
    if not result.success:
        raise RuntimeError(
            f"git channel: could not run git in sandbox {name!r}: {_message(result)}"
        )
    _check_version(result.stdout, f"in sandbox {name!r}")


def _check_version(text: str, where: str) -> None:
    minimum = ".".join(str(n) for n in MIN_GIT_VERSION)
    found = re.match(r"git version (\d+)\.(\d+)", text.strip())
    if found is None:
        raise RuntimeError(
            f"git channel: could not read the version of git {where} from {text.strip()[:200]!r}; it needs git {minimum} or later."
        )
    if (int(found[1]), int(found[2])) < MIN_GIT_VERSION:
        raise RuntimeError(
            f"git channel: git {where} is version {found[1]}.{found[2]}; it needs git {minimum} or later."
        )


# Seeding

# Reads `path` and makes the seed, as the sandbox's default user, writing nothing in
# `path`: with a commit checked out in `path`'s repository, the base is that commit, and
# the working tree is staged as `git add -A` stages it (ignore rules and `path`'s own
# configuration honoured) into a temporary index and object directory that borrow the
# repository's objects; otherwise the files are staged as in a new repository. Packs the
# base and its whole tree, without its ancestors, and the seed's own objects. Prints
# `absent`, or the temporary directory, the base (empty without one), the seed and the
# pack's size.
# $1 path, $2 the seed commit's message.
_SEED = r"""
set -u
path=$1
refuse() { echo "$1"; exit 3; }
if [ ! -e "$path" ] && [ ! -L "$path" ]; then echo absent; exit 0; fi
[ -d "$path" ] || refuse "is not a directory"
cd "$path" || exit 1
here=$(pwd -P) || exit 1
repo=0
if [ -e .git ] || [ -L .git ]; then
  { [ -d .git ] && [ ! -L .git ]; } || refuse "has a .git that is not a directory"
  repo=1
elif top=$(git rev-parse --show-toplevel 2>/dev/null); then
  refuse "lies inside the git repository at $top but is not its top level"
fi
tmp=$(mktemp -d) || exit 1
echo "tmp $tmp"
mkdir "$tmp/objects" || exit 1
base=
if [ $repo = 1 ]; then
  base=$(git --git-dir=.git rev-parse -q --verify 'HEAD^{commit}') || base=
fi
if [ -n "$base" ]; then
  export GIT_DIR="$here/.git" GIT_OBJECT_DIRECTORY="$tmp/objects" \
    GIT_ALTERNATE_OBJECT_DIRECTORIES="$here/.git/objects"
else
  git init -q --bare "$tmp/new" || exit 1
  export GIT_DIR="$tmp/new"
fi
export GIT_INDEX_FILE="$tmp/index" GIT_WORK_TREE="$here"
if [ -n "$base" ]; then git read-tree "$base" || exit 1; fi
git add -A || exit 1
tree=$(git write-tree) || exit 1
if [ -n "$base" ] && [ "$tree" = "$(git rev-parse "$base^{tree}")" ]; then
  seed=$base
elif [ -n "$base" ]; then
  seed=$(git commit-tree "$tree" -p "$base" -m "$2") || exit 1
else
  seed=$(git commit-tree "$tree" -m "$2") || exit 1
fi
if [ -n "$base" ]; then
  git rev-list --objects --no-object-names --no-walk "$base" > "$tmp/list" || exit 1
  git rev-list --objects --no-object-names "$seed" --not "$base" >> "$tmp/list" || exit 1
else
  git rev-list --objects --no-object-names "$seed" > "$tmp/list" || exit 1
fi
git pack-objects -q --stdout < "$tmp/list" > "$tmp/seed.pack" || exit 1
echo "base $base"
echo "seed $seed"
echo "size $(wc -c < "$tmp/seed.pack")"
"""

_SEED_MESSAGE = "Seed the swarm's shared repository from the task's working tree"


# Creates the hub and seeds it from `path` in the sample's default sandbox, as its
# default user. Raises RuntimeError, naming the path and the reason, when `path` cannot
# seed it.
async def seed_hub(sandbox: SandboxEnvironment, path: str, branch: str) -> Hub:
    where = f"git channel: {path!r} in the default sandbox"
    _check_local_path(sandbox, path, where)
    root = Path(tempfile.mkdtemp(prefix="inspect-swarm-hub-"))
    try:
        await _host_git(
            None, "init", "-q", "--bare", "--template=", str(root / "hub.git")
        )
        hub_dir = root / "hub.git"
        await _host_git(hub_dir, "config", "gc.auto", "0")
        result = await _sh(sandbox, _SEED, path, _SEED_MESSAGE, env=_SWARM_IDENT)
        if result.returncode == _REFUSED:
            raise RuntimeError(f"{where} {_message(result)}.")
        fields = _fields(result.stdout)
        tmp = fields.get("tmp")
        try:
            if not result.success:
                raise RuntimeError(
                    f"{where} could not seed the hub: {_message(result)}"
                )
            if _lines(result.stdout) == ["absent"]:
                empty = (await _host_git(hub_dir, "mktree", input=b"")).decode().strip()
                seed = (
                    (
                        await _host_git(
                            hub_dir,
                            "commit-tree",
                            empty,
                            "-m",
                            _SEED_MESSAGE,
                            env=_SWARM_IDENT,
                        )
                    )
                    .decode()
                    .strip()
                )
                return Hub(root, branch, None, seed, sandbox, path)
            base = fields.get("base") or None
            seed = fields.get("seed", "")
            if not all(_SHA1.fullmatch(c) for c in (seed, base or seed)):
                raise RuntimeError(
                    f"{where} holds a repository whose object format is not SHA-1, which the git channel does not support."
                )
            size = int(fields["size"])
            if size > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE:
                raise RuntimeError(
                    f"{where}: its base and seed transfer to the host as {size} bytes, over the sandbox's file-read limit of {SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR}."
                )
            pack = await sandbox.read_file(f"{tmp}/seed.pack", text=False)
        finally:
            if tmp is not None:
                await _remove(sandbox, None, tmp)
        if base is not None:
            (hub_dir / "shallow").write_text(f"{base}\n")
        await _install(root, pack, strict=False)
        for commit in (base, seed):
            if commit is not None and not await _has_commit(hub_dir, commit):
                raise RuntimeError(
                    f"{where}: the seed's transfer lacks commit {commit}."
                )
        gitlink = await _gitlink(hub_dir, seed, [])
        if gitlink is not None:
            raise RuntimeError(
                f"{where} holds a submodule or nested repository ({gitlink!r}), and submodules are not supported."
            )
        return Hub(root, branch, base, seed, sandbox, path)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


def _check_local_path(sandbox: SandboxEnvironment, path: str, where: str) -> None:
    if not _is_local(sandbox):
        return
    root = os.path.realpath(sandbox.as_type(LocalSandboxEnvironment).directory.name)
    resolved = os.path.realpath(os.path.join(root, path))
    if posixpath.isabs(path) or not (resolved == root or _inside(resolved, root)):
        raise RuntimeError(
            f"{where}: in the local sandbox the path must be relative and resolve, symbolic links included, inside the sample's directory."
        )


# Clones

# Makes a member's clone, as the member. In a shared sandbox (a source given) it is a
# clone of `path`'s repository sharing its objects when there is a base, and otherwise a
# new repository; in a member's own sandbox it is the repository already at the clone's
# directory, which must hold the base, or a new one where there is neither base nor
# repository. Then sets the member's committer identity and `origin`, whose URL does not
# exist.
# $1 the clone's directory, $2 the source (empty in a member's own sandbox), $3 the base
# (empty without one), $4 the committer name, $5 the committer email, $6 origin's URL.
_CLONE = r"""
set -u
dir=$1 source=$2 base=$3
refuse() { echo "$1"; exit 3; }
if [ -n "$source" ]; then
  if [ -n "$base" ]; then
    src=$(cd "$source" && pwd -P) || exit 1
    git -c safe.directory="$src" -c safe.directory="$src/.git" \
      clone -q --shared --no-checkout -- "$src" "$dir" || exit 1
  else
    git init -q "$dir" || exit 1
  fi
elif [ -n "$base" ]; then
  [ -d "$dir/.git" ] || refuse "has no git repository, and the shared repository's base is $base"
  git -C "$dir" cat-file -e "$base^{commit}" 2>/dev/null \
    || refuse "has a git repository that lacks the base commit $base"
elif [ ! -e "$dir/.git" ]; then
  git init -q "$dir" || exit 1
fi
cd "$dir" || exit 1
git config user.name "$4" || exit 1
git config user.email "$5" || exit 1
git config remote.origin.url "$6" || exit 1
git config --replace-all remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' || exit 1
"""

# Checks the clone's `branch` out at the seed, tracked files forced to the seed's, with
# `origin/<branch>` as its upstream.
# $1 the branch, $2 the seed.
_CHECKOUT = r"""
set -u
git checkout -q -f -B "$1" "$2" || exit 1
git branch -q --set-upstream-to="origin/$1" "$1" || exit 1
"""


# Makes a member's clone and brings it to the hub's branches (`tips`), with the hub's
# branch checked out at the seed. `source` is `path` in a shared sandbox, whose
# repository the clone is made from, or None when the clone is the repository at the
# target's directory in the member's own sandbox. Raises RuntimeError naming the
# sandbox and the clone's directory.
async def make_clone(
    hub: Hub,
    target: GitTarget,
    *,
    source: str | None,
    member: str,
    tips: Mapping[str, str],
    sandbox_name: str,
) -> None:
    where = f"git channel: the clone {target.dir!r} in sandbox {sandbox_name!r}"
    result = await _sh(
        target.sandbox,
        _CLONE,
        target.dir,
        source or "",
        hub.base or "",
        member,
        f"{member}@inspect-swarm.invalid",
        ORIGIN_URL,
        user=target.user,
    )
    if not result.success:
        raise RuntimeError(f"{where} {_message(result)}")
    try:
        await fetch(hub, target, tips)
    except ToolError as ex:
        raise RuntimeError(
            f"{where} could not receive the hub's commits: {ex.message}"
        ) from ex
    result = await _sh(
        target.sandbox,
        _CHECKOUT,
        hub.branch,
        hub.seed,
        user=target.user,
        cwd=target.dir,
    )
    if not result.success:
        raise RuntimeError(
            f"{where} could not check out {hub.branch!r}: {_message(result)}"
        )


# Fetch

# Reports what the clone holds of the hub: refuses when it lacks the base, then prints
# each of the given commits it has, its `origin/*` refs and its local branches' tips.
# $1 the base (empty without one), then the hub's branch tips.
_FETCH_PROBE = r"""
set -u
base=$1; shift
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
for c in "$@"; do
  if git cat-file -e "$c^{commit}" 2>/dev/null; then echo "have $c"; fi
done
git for-each-ref --format='ref %(objectname) %(refname)' refs/remotes/origin/ || exit 1
git for-each-ref --format='head %(objectname)' refs/heads/ || exit 1
"""

# Installs the pack, if any, then makes the clone's `origin/*` exactly the given refs:
# deletes the others first, so that a stale ref cannot block a new one's name.
# $1 the pack (empty for none), $2 the deletions, $3 the updates, as update-ref input.
_FETCH_APPLY = r"""
set -u
if [ -n "$1" ]; then git index-pack --stdin --fix-thin < "$1" > /dev/null || exit 1; fi
printf '%s' "$2" | git update-ref --no-deref --stdin || exit 1
printf '%s' "$3" | git update-ref --stdin || exit 1
"""


# Brings every hub branch into the clone as `origin/<branch>`, with the objects it
# needs, and removes every other `origin/*` ref. Raises ToolError when the clone lacks
# the base or the transfer fails.
async def fetch(hub: Hub, target: GitTarget, tips: Mapping[str, str]) -> None:
    wants = sorted(set(tips.values()))
    probe = await _tool_sh(target, _FETCH_PROBE, hub.base or "", *wants, action="fetch")
    held: set[str] = set()
    candidates: set[str] = {hub.base} if hub.base else set()
    origin: list[str] = []
    for kind, rest in _pairs(probe.stdout):
        if kind == "have" and rest in wants:
            held.add(rest)
            candidates.add(rest)
        elif kind == "ref":
            sha, _, ref = rest.partition(" ")
            if _SHA1.fullmatch(sha):
                candidates.add(sha)
            if ref.startswith("refs/remotes/origin/") and not any(
                c.isspace() for c in ref
            ):
                origin.append(ref)
        elif kind == "head" and _SHA1.fullmatch(rest):
            candidates.add(rest)
    try:
        haves = await _commits_in(hub.git_dir, candidates)
        need = [want for want in wants if want not in held]
        pack = (
            await _host_git(
                hub.git_dir,
                "pack-objects",
                "-q",
                "--revs",
                "--thin",
                "--stdout",
                input=_revs(need, haves),
            )
            if need
            else b""
        )
    except (_GitError, TimeoutError) as ex:
        raise ToolError(f"git_fetch failed: {ex}") from ex
    wanted = {f"refs/remotes/origin/{branch}" for branch in tips}
    deletions = "".join(f"delete {ref}\n" for ref in origin if ref not in wanted)
    updates = "".join(
        f"update refs/remotes/origin/{branch} {tip}\n" for branch, tip in tips.items()
    )
    tmp = await _mktemp(target, "fetch") if _pack_count(pack) else None
    try:
        if tmp is not None:
            await _tool_call(
                target.sandbox.write_file(f"{tmp}/fetch.pack", pack, user=target.user),
                "fetch",
            )
        await _tool_sh(
            target,
            _FETCH_APPLY,
            f"{tmp}/fetch.pack" if tmp else "",
            deletions,
            updates,
            action="fetch",
        )
    finally:
        if tmp is not None:
            await _remove(target.sandbox, target.user, tmp)


# Push

# Reports what a push of the clone's branch would transfer: refuses when the clone lacks
# the base or has no such branch, then prints the branch, its tip, which of the given hub
# commits the clone has, the number of commits the hub lacks and the commits they build
# on (the boundary).
# $1 the base (empty without one), $2 the branch (empty for the checked-out one), then the
# hub commits to measure against.
_PUSH_PROBE = r"""
set -u
base=$1 branch=$2; shift 2
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
if [ -z "$branch" ]; then
  branch=$(git symbolic-ref -q --short HEAD) \
    || { echo "no branch is checked out in the clone; name the branch to push"; exit 3; }
fi
tip=$(git rev-parse -q --verify "refs/heads/$branch^{commit}") \
  || { echo "the clone has no branch named $branch"; exit 3; }
echo "branch $branch"
echo "tip $tip"
not=
for c in "$@"; do
  if git cat-file -e "$c^{commit}" 2>/dev/null; then echo "have $c"; not="$not ^$c"; fi
done
out=$(git rev-list --boundary "$tip" $not) || exit 1
echo "new $(printf '%s\n' "$out" | grep -c '^[^-]')"
printf '%s\n' "$out" | sed -n 's/^-/boundary /p'
"""

# Packs the commits from the tip that the given hub commits do not reach, with their
# objects, into a new temporary directory. Prints the directory and the pack's size.
# $1 the tip, then the hub commits the clone has.
_PUSH_PACK = r"""
set -u
tip=$1; shift
tmp=$(mktemp -d) || exit 1
echo "tmp $tmp"
{ echo "$tip"; for c in "$@"; do echo "^$c"; done; } \
  | git pack-objects -q --revs --stdout > "$tmp/push.pack" || exit 1
echo "size $(wc -c < "$tmp/push.pack")"
"""


# Brings a member's branch (None for the one checked out in its clone) into the hub's
# object store and checks it, without moving any branch. The caller commits the push:
# it moves the branch to the check's `new` only if the branch is still at `old` and the
# name still coexists with every hub branch. Raises ToolError naming the check the push
# failed, or the transfer's failure.
async def receive_push(
    hub: Hub, target: GitTarget, branch: str | None, tips: Mapping[str, str]
) -> PushCheck:
    if branch is not None:
        _check_branch(branch, tips)
    measure: set[str] = {*tips.values(), hub.seed}
    if hub.base is not None:
        measure.add(hub.base)
    probe = await _tool_sh(
        target,
        _PUSH_PROBE,
        hub.base or "",
        branch or "",
        *sorted(measure),
        action="push",
    )
    fields = _fields(probe.stdout)
    name, tip, new = (fields.get(key, "") for key in ("branch", "tip", "new"))
    if branch is not None and name != branch:
        raise _unreadable("push")
    _check_branch(name, tips)
    pairs = _pairs(probe.stdout)
    held = [rest for kind, rest in pairs if kind == "have" and rest in measure]
    boundary = [rest for kind, rest in pairs if kind == "boundary"]
    if not (
        _SHA1.fullmatch(tip)
        and new.isdigit()
        and all(_SHA1.fullmatch(c) for c in boundary)
    ):
        raise _unreadable("push")
    try:
        present = await _commits_in(hub.git_dir, [tip, *boundary])
        for commit in boundary:
            if commit not in present:
                raise ToolError(_before_base(hub, commit))
        if tip not in present:
            if int(new) == 0:
                # the tip is reachable from the base but is not the base
                raise ToolError(_before_base(hub, tip))
            pack = await _push_pack(target, tip, held)
            try:
                await _install(hub.root, pack, strict=True)
            except _GitError as ex:
                raise ToolError(
                    f"git_push was refused: git's object checks failed: {ex}"
                ) from ex
            if not await _has_commit(hub.git_dir, tip):
                raise ToolError(
                    "git_push was refused: the transfer did not hold the branch's tip."
                )
        known = [*tips.values(), hub.seed]
        older = await _task_root(hub, tip, known)
        if older is not None:
            raise ToolError(_before_base(hub, older))
        gitlink = await _gitlink(hub.git_dir, tip, known)
        if gitlink is not None:
            raise ToolError(
                f"git_push was refused: a commit's tree holds a submodule ({gitlink!r}), and submodules are not supported."
            )
        old = tips.get(name)
        if old is None:
            outcome: Literal["update", "up_to_date", "diverged"] = "update"
        elif tip == old or await _is_ancestor(hub.git_dir, tip, old):
            outcome = "up_to_date"
        elif await _is_ancestor(hub.git_dir, old, tip):
            outcome = "update"
        else:
            outcome = "diverged"
    except (_GitError, TimeoutError) as ex:
        raise ToolError(f"git_push failed: {ex}") from ex
    return PushCheck(branch=name, old=old, new=tip, outcome=outcome)


# Checks, without trusting the member's clone, that a push brings no history from
# before the base: every commit the hub holds has all its history down to the base or a
# root commit, so a push that brings any such history brings a root commit of the
# task's own history, which `path`'s repository holds. Returns that root, or None.
async def _task_root(hub: Hub, tip: str, known: Sequence[str]) -> str | None:
    if hub.base is None:
        return None
    roots = (
        (
            await _host_git(
                hub.git_dir, "rev-list", "--max-parents=0", tip, "--not", *known
            )
        )
        .decode()
        .split()
    )
    if not roots:
        return None
    result = await _tool_call(
        _sh(
            hub.sandbox, _HAS_COMMITS, hub.path, input="".join(f"{r}\n" for r in roots)
        ),
        "push",
    )
    if not result.success:
        raise ToolError(f"git_push failed: {_message(result)}")
    found = [
        line.split()[0] for line in _lines(result.stdout) if line.endswith(" commit")
    ]
    return found[0] if found else None


# Prints each commit id on stdin that `path`'s repository holds, with its type.
# $1 path.
_HAS_COMMITS = r"""
set -u
git --git-dir="$1/.git" cat-file --batch-check='%(objectname) %(objecttype)' || exit 1
"""


def _check_branch(name: str, tips: Mapping[str, str]) -> None:
    error = branch_name_error(name, tips)
    if error is not None:
        raise ToolError(
            f"git_push was refused: {error} Rename the branch and push again."
        )


def _before_base(hub: Hub, commit: str) -> str:
    return (
        f"git_push was refused: the branch's history reaches {commit}, a commit of the task's history from before the shared repository's base {hub.base}. "
        f"Rebase the work onto origin/{hub.branch} and push again."
    )


async def _push_pack(target: GitTarget, tip: str, held: Sequence[str]) -> bytes:
    result = await _tool_sh(target, _PUSH_PACK, tip, *held, action="push")
    fields = _fields(result.stdout)
    tmp = fields.get("tmp")
    if not tmp:
        raise _unreadable("push")
    try:
        size = fields.get("size", "")
        if not size.isdigit():
            raise _unreadable("push")
        if int(size) > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE:
            raise ToolError(
                f"git_push was refused: its transfer is {int(size)} bytes, over the sandbox's file-read limit of {SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR}. Keep build outputs and dependencies out of commits (list them in .gitignore)."
            )
        return await _tool_call(
            target.sandbox.read_file(f"{tmp}/push.pack", text=False, user=target.user),
            "push",
        )
    finally:
        await _remove(target.sandbox, target.user, tmp)


# The final write

# Writes the result into `path` as files only, from a new git directory outside it with
# `path` as its working tree, under no configuration but git's defaults and no hook or
# fsmonitor: sets the index to the seed's tree, then resets index and working tree to the
# result's, which writes only the paths that differ between them. Every file and
# directory it creates is created without group or other write permission.
# $1 the temporary directory holding the pack, $2 path, $3 the seed, $4 the result, $5 1
# when `path`'s repository holds the base, whose objects the git directory borrows.
_FINAL = r"""
set -u
umask 022
tmp=$1 path=$2 seed=$3 result=$4
unset GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG \
  GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT GIT_CEILING_DIRECTORIES GIT_ATTR_SOURCE
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null HOME="$tmp" \
  XDG_CONFIG_HOME="$tmp/xdg" GIT_DIR="$tmp/git" GIT_INDEX_FILE="$tmp/index"
git init -q --bare --template= "$GIT_DIR" || exit 1
git config core.bare false || exit 1
if [ "$5" = 1 ]; then
  (cd "$path/.git/objects" && pwd -P) > "$GIT_DIR/objects/info/alternates" || exit 1
fi
git index-pack --stdin --fix-thin < "$tmp/result.pack" > /dev/null || exit 1
mkdir -p "$path" || exit 1
git read-tree "$seed" || exit 1
git -c core.hooksPath=/dev/null -c core.fsmonitor=false --work-tree="$path" \
  read-tree --reset -u "$seed" "$result" || exit 1
"""


# Writes the paths that differ between the seed and `result` into the task's directory
# in the sample's default sandbox, as its default user, leaving everything else there
# as it was. Protected from cancellation and bounded by `timeout` instead: a write cut
# short for any reason has failed, and raises RuntimeError.
async def final_write(hub: Hub, result: str, timeout: float) -> None:
    sandbox, path = hub.sandbox, hub.path
    where = f"git channel: the final write into {path!r} in the default sandbox"
    tmp: list[str] = []
    try:
        with anyio.fail_after(timeout, shield=True):
            await _final_write(hub, result, tmp)
    except TimeoutError as ex:
        raise RuntimeError(
            f"{where} did not finish within {timeout:g} seconds."
        ) from ex
    except Exception as ex:
        raise RuntimeError(f"{where} failed: {ex}") from ex
    finally:
        for directory in tmp:
            await _remove(sandbox, None, directory)


async def _final_write(hub: Hub, result: str, tmp: list[str]) -> None:
    sandbox = hub.sandbox
    if result == hub.seed:
        return
    pack = await _host_git(
        hub.git_dir,
        "pack-objects",
        "-q",
        "--revs",
        "--thin",
        "--stdout",
        input=_revs([hub.seed, result], [hub.base] if hub.base else []),
    )
    made = await sandbox.exec(["mktemp", "-d"], timeout=_remaining())
    if not made.success:
        raise RuntimeError(_message(made))
    tmp.append(made.stdout.strip())
    await sandbox.write_file(f"{tmp[0]}/result.pack", pack)
    written = await _sh(
        sandbox,
        _FINAL,
        tmp[0],
        hub.path,
        hub.seed,
        result,
        "1" if hub.base else "0",
        timeout=_remaining(),
    )
    if not written.success:
        raise RuntimeError(_message(written))


# the seconds left before the innermost deadline, as a sandbox command's timeout
def _remaining() -> int:
    left = anyio.current_effective_deadline() - anyio.current_time()
    return _SANDBOX_TIMEOUT if math.isinf(left) else max(1, math.ceil(left))


# Sandbox calls


async def _sh(
    sandbox: SandboxEnvironment,
    script: str,
    *args: str,
    user: str | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    input: str | None = None,
    timeout: int = _SANDBOX_TIMEOUT,
) -> ExecResult[str]:
    return await sandbox.exec(
        ["sh", "-c", script, "sh", *args],
        input=input,
        user=user,
        cwd=cwd,
        env=env,
        timeout=timeout,
    )


# a script run in a member's clone during its tool call, any failure a ToolError
async def _tool_sh(
    target: GitTarget, script: str, *args: str, action: str
) -> ExecResult[str]:
    result = await _tool_call(
        _sh(target.sandbox, script, *args, user=target.user, cwd=target.dir), action
    )
    if not result.success:
        raise ToolError(f"git_{action} failed: {_message(result)}")
    return result


# a sandbox call made during a member's tool call: any failure of the call (an error,
# a timeout, output over a limit) is a ToolError the member can act on
async def _tool_call(call: Awaitable[_T], action: str) -> _T:
    try:
        return await call
    except Exception as ex:
        raise ToolError(f"git_{action} failed: {type(ex).__name__}: {ex}") from ex


async def _mktemp(target: GitTarget, action: str) -> str:
    result = await _tool_call(
        target.sandbox.exec(
            ["mktemp", "-d"], user=target.user, timeout=_SANDBOX_TIMEOUT
        ),
        action,
    )
    if not result.success:
        raise ToolError(f"git_{action} failed: {_message(result)}")
    return result.stdout.strip()


# removes a temporary directory in a sandbox, best effort, whatever cancels the caller
async def _remove(
    sandbox: SandboxEnvironment, user: str | None, directory: str
) -> None:
    with anyio.move_on_after(_CLEANUP_TIMEOUT, shield=True):
        try:
            await sandbox.exec(
                ["rm", "-rf", "--", directory], user=user, timeout=_CLEANUP_TIMEOUT
            )
        except Exception:
            pass


def _unreadable(action: str) -> ToolError:
    return ToolError(
        f"git_{action} failed: the clone's git reported its state in a form the channel cannot read."
    )


def _fields(stdout: str) -> dict[str, str]:
    return {kind: rest for kind, rest in _pairs(stdout)}


def _pairs(stdout: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in _lines(stdout):
        kind, _, rest = line.partition(" ")
        pairs.append((kind, rest.strip()))
    return pairs


# Host git


class _GitError(RuntimeError):
    pass


def _host_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    env.update(extra or {})
    return env


async def _host_git(
    git_dir: Path | None,
    *args: str,
    input: bytes | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    cmd = ["git", *(["--git-dir", str(git_dir)] if git_dir else []), *args]
    with anyio.fail_after(_HOST_TIMEOUT):
        result = await anyio.run_process(
            cmd, input=input, check=False, env=_host_env(env)
        )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise _GitError(
            f"git {args[0]}: {message[:2000] or f'exit status {result.returncode}'}"
        )
    return result.stdout


# pack-objects input: the commits wanted, then those the receiver has
def _revs(wanted: Iterable[str], have: Iterable[str]) -> bytes:
    return "".join([*(f"{c}\n" for c in wanted), *(f"^{c}\n" for c in have)]).encode()


# the number of objects in a pack, from its header
def _pack_count(pack: bytes) -> int:
    return int.from_bytes(pack[8:12], "big") if len(pack) >= 12 else 0


# Indexes a pack outside the hub's object store, with git's strict object checks when
# asked (which also refuse a pack naming an object the hub lacks), and moves it into
# the store only once it passed, so that nothing from a refused pack is installed.
async def _install(root: Path, pack: bytes, *, strict: bool) -> None:
    if _pack_count(pack) == 0:
        return
    incoming = root / "incoming"
    incoming.mkdir(exist_ok=True)
    stem = incoming / uuid.uuid4().hex
    files = [stem.with_suffix(suffix) for suffix in (".pack", ".rev", ".idx")]
    try:
        files[0].write_bytes(pack)
        output = await _host_git(
            root / "hub.git",
            "index-pack",
            *(["--strict"] if strict else []),
            "-o",
            str(files[2]),
            str(files[0]),
        )
        name = output.decode().split()[-1]
        store = root / "hub.git" / "objects" / "pack"
        # the index last: git finds a pack by its index
        for file in files:
            if file.exists():
                os.replace(file, store / f"pack-{name}{file.suffix}")
    finally:
        for file in files:
            file.unlink(missing_ok=True)


async def _has_commit(git_dir: Path, commit: str) -> bool:
    return commit in await _commits_in(git_dir, [commit])


# the given ids that name commits in the hub's object store
async def _commits_in(git_dir: Path, ids: Iterable[str]) -> set[str]:
    ids = sorted(set(ids))
    if not ids:
        return set()
    output = await _host_git(
        git_dir,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        input="".join(f"{i}\n" for i in ids).encode(),
    )
    found: set[str] = set()
    for line in output.decode().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit":
            found.add(parts[0])
    return found


async def _is_ancestor(git_dir: Path, ancestor: str, commit: str) -> bool:
    cmd = [
        "git",
        "--git-dir",
        str(git_dir),
        "merge-base",
        "--is-ancestor",
        ancestor,
        commit,
    ]
    with anyio.fail_after(_HOST_TIMEOUT):
        result = await anyio.run_process(cmd, check=False, env=_host_env())
    if result.returncode not in (0, 1):
        raise _GitError(
            f"git merge-base: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.returncode == 0


# The name of the first gitlink entry in a tree reachable from `tip` and not from
# `known`, or None. Trees reachable from `known` were checked when they entered.
async def _gitlink(git_dir: Path, tip: str, known: Iterable[str]) -> str | None:
    listed = await _host_git(
        git_dir,
        "rev-list",
        "--objects",
        "--no-object-names",
        "--filter=object:type=tree",
        tip,
        "--not",
        *sorted(set(known)),
    )
    if not listed.strip():
        return None
    contents = await _host_git(git_dir, "cat-file", "--batch", input=listed)
    at = 0
    while at < len(contents):
        header_end = contents.index(b"\n", at)
        _, kind, size = contents[at:header_end].split(b" ")
        body = contents[header_end + 1 : header_end + 1 + int(size)]
        at = header_end + 1 + int(size) + 1
        if kind != b"tree":
            continue
        entry = 0
        while entry < len(body):
            space = body.index(b" ", entry)
            nul = body.index(b"\0", space)
            if body[entry:space] == b"160000":
                return body[space + 1 : nul].decode(errors="replace")
            entry = nul + 21
    return None
