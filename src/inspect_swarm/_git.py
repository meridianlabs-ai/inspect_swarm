import math
import os
import posixpath
import re
import shutil
import subprocess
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

# a clone's `origin/*` ref, as git names it: no ASCII space or control character
_ORIGIN_REF = re.compile(r"refs/remotes/origin/[^\x00-\x20\x7f]+")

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
# creates it; `up_to_date`: the tip is the branch's; `diverged`: the tip does not
# fast-forward the branch (it is behind the branch or has diverged from it).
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


# A shell function for the scripts that make or remove a temporary directory: prints
# ${TMPDIR:-/tmp}, or else /tmp, resolved, whichever does not lie inside the directory
# $1 (empty for none), so that the seed never stages, and the final write never writes,
# its own temporary files.
_SCRATCH_ROOT = r"""
scratch_root() {
  p=
  if [ -n "$1" ]; then p=$(cd "$1" 2>/dev/null && pwd -P) || p=; fi
  for d in "${TMPDIR:-/tmp}" /tmp; do
    r=$(cd "$d" 2>/dev/null && pwd -P) || continue
    if [ -n "$p" ]; then case $r/ in "${p%/}"/*) continue ;; esac; fi
    echo "$r"; return 0
  done
  return 1
}
"""

# Seeding

# Reads `path` and makes the seed, as the sandbox's default user, writing nothing in
# `path`: refuses a `path` inside a repository's own files, or one that is absent or not
# a repository's top level and lies inside a repository; with a commit checked out in
# `path`'s repository, the base is that commit, and the working tree is staged as
# `git add -A` stages it (ignore rules, the index's tracked paths and `path`'s own
# configuration honoured, its hooks and fsmonitor not run) from a temporary git directory
# outside `path` that holds copies of the index, the shallow boundary and the
# repository's own ignore and attribute files, and reads its objects; otherwise the
# files are staged as in a new repository. Packs the base and its whole tree, without
# its ancestors, and the seed's own objects. Prints `absent`, or the temporary
# directory, the base (empty without one), the seed and the pack's size.
# $1 path, $2 the seed commit's message, $3 the temporary directory's name.
_SEED = (
    _SCRATCH_ROOT
    + r"""
set -u
path=$1
refuse() { echo "$1"; exit 3; }
if [ -e "$path" ] || [ -L "$path" ]; then
  [ -d "$path" ] || refuse "is not a directory"
  probe=$path
else
  probe=$(dirname -- "$path")
  while [ ! -e "$probe" ] && [ ! -L "$probe" ]; do probe=$(dirname -- "$probe"); done
  [ -d "$probe" ] || refuse "lies below $probe, which is not a directory"
fi
if [ "$(git -C "$probe" rev-parse --is-inside-git-dir 2>/dev/null)" = true ]; then
  refuse "lies inside a git repository's own files"
fi
repo=0
if [ "$probe" = "$path" ] && { [ -e "$path/.git" ] || [ -L "$path/.git" ]; }; then
  { [ -d "$path/.git" ] && [ ! -L "$path/.git" ]; } || refuse "has a .git that is not a directory"
  repo=1
elif top=$(git -C "$probe" rev-parse --show-toplevel 2>/dev/null); then
  refuse "lies inside the git repository at $top but is not its top level"
fi
[ "$probe" = "$path" ] || { echo absent; exit 0; }
root=$(scratch_root "$path") || refuse "has no temporary directory outside it: TMPDIR and /tmp lie inside it"
cd "$path" || exit 1
here=$(pwd -P) || exit 1
base=
if [ $repo = 1 ]; then
  format=$(git --git-dir=.git rev-parse --show-object-format) || exit 1
  [ "$format" = sha1 ] || refuse "holds a repository whose object format is $format, and the git channel supports only SHA-1"
  base=$(git --git-dir=.git rev-parse -q --verify 'HEAD^{commit}') || base=
fi
tmp=$root/$3
mkdir -m 700 "$tmp" || exit 1
echo "tmp $tmp"
git init -q --bare --template= --object-format=sha1 "$tmp/git" || exit 1
mkdir -p "$tmp/git/info" || exit 1
config=/dev/null
if [ -n "$base" ]; then
  task=$here/.git config=$here/.git/config objects=$here/.git/objects
  # a split index's shared part is read, and refreshed, beside the index's copy
  for f in "$task/index" "$task"/sharedindex.* "$task/shallow" "$task/info/exclude" \
    "$task/info/attributes"; do
    if [ -f "$f" ]; then cp "$f" "$tmp/git/${f#"$task/"}" || exit 1; fi
  done
fi
# the repository's configuration, then no hook, no fsmonitor and no split index
export GIT_DIR="$tmp/git" GIT_INDEX_FILE="$tmp/git/index" GIT_WORK_TREE="$here" \
  GIT_CONFIG_COUNT=4 GIT_CONFIG_KEY_0=include.path GIT_CONFIG_VALUE_0="$config" \
  GIT_CONFIG_KEY_1=core.hooksPath GIT_CONFIG_VALUE_1=/dev/null \
  GIT_CONFIG_KEY_2=core.fsmonitor GIT_CONFIG_VALUE_2=false \
  GIT_CONFIG_KEY_3=core.splitIndex GIT_CONFIG_VALUE_3=false
alternates=$tmp/git/objects/info/alternates
mkdir -p "$tmp/git/objects/info" || exit 1
if [ -n "$base" ] && [ ! -f "$GIT_INDEX_FILE" ]; then
  printf '%s\n' "$objects" > "$alternates" && git read-tree "$base" && rm "$alternates" || exit 1
fi
# Staged without the repository's objects: git refreshes the timestamp of an object it
# would write and finds there. The tree's other objects are the repository's.
git add -A || exit 1
tree=$(git write-tree --missing-ok) || exit 1
if [ -n "$base" ]; then printf '%s\n' "$objects" > "$alternates" || exit 1; fi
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
echo "size $(($(wc -c < "$tmp/seed.pack")))"
"""
)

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
        name = _scratch_name()
        try:
            result = await _sh(
                sandbox,
                _SEED,
                _shell_path(path),
                _SEED_MESSAGE,
                name,
                env=_SWARM_IDENT,
            )
            if result.returncode == _REFUSED:
                raise RuntimeError(f"{where} {_message(result)}.")
            fields = _fields(result.stdout)
            tmp = fields.get("tmp")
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
            if not tmp:
                raise RuntimeError(f"{where} could not seed the hub: {result.stdout}")
            pack = await sandbox.read_file(f"{tmp}/seed.pack", text=False)
        finally:
            await _remove(sandbox, None, name, outside=_shell_path(path))
        if base is not None:
            (hub_dir / "shallow").write_text(f"{base}\n")
        quarantine = await _quarantine(root, pack, strict=False)
        if quarantine is not None:
            try:
                _admit(root, quarantine / "pack")
            finally:
                shutil.rmtree(quarantine, ignore_errors=True)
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
# directory, which must use SHA-1 and hold the base, or a new one where there is neither
# base nor repository. Then sets the member's identity as author and committer, and
# `origin`, whose URL does not exist, as where a plain `git push` goes; refuses a clone
# whose configuration sends `origin` anywhere else.
# $1 the clone's directory, $2 the source (empty in a member's own sandbox), $3 the base
# (empty without one), $4 the member's name, $5 its email, $6 origin's URL, $7 the
# temporary directory's name.
_CLONE = (
    _SCRATCH_ROOT
    + r"""
set -u
dir=$1 source=$2 base=$3
refuse() { echo "$1"; exit 3; }
if [ -n "$source" ]; then
  if [ -n "$base" ]; then
    src=$(cd "$source" && pwd -P) || exit 1
    root=$(scratch_root "") || { echo "no temporary directory: neither TMPDIR nor /tmp exists"; exit 1; }
    tmp=$root/$7
    mkdir -m 700 "$tmp" || exit 1
    # The task's repository may belong to another user. Trust it for this clone alone,
    # beside the member's own global configuration: git 2.34's ownership check reads
    # safe.directory from global or system configuration only.
    if [ -n "${GIT_CONFIG_GLOBAL:-}" ]; then
      git config --file "$tmp/config" --add include.path "$GIT_CONFIG_GLOBAL" || exit 1
    else
      git config --file "$tmp/config" --add include.path "${XDG_CONFIG_HOME:-${HOME:-/}/.config}/git/config" || exit 1
      git config --file "$tmp/config" --add include.path "${HOME:-/}/.gitconfig" || exit 1
    fi
    git config --file "$tmp/config" --add safe.directory "$src" || exit 1
    git config --file "$tmp/config" --add safe.directory "$src/.git" || exit 1
    GIT_CONFIG_GLOBAL=$tmp/config git clone -q --shared --no-checkout -- "$src" "$dir" || exit 1
  else
    git init -q --object-format=sha1 "$dir" || exit 1
  fi
elif [ -e "$dir/.git" ]; then
  format=$(git -C "$dir" rev-parse --show-object-format) || exit 1
  [ "$format" = sha1 ] || refuse "has a git repository whose object format is $format, and the git channel supports only SHA-1"
  if [ -n "$base" ]; then
    git -C "$dir" cat-file -e "$base^{commit}" 2>/dev/null \
      || refuse "has a git repository that lacks the base commit $base"
  fi
elif [ -n "$base" ]; then
  refuse "has no git repository, and the shared repository's base is $base"
else
  git init -q --object-format=sha1 "$dir" || exit 1
fi
cd "$dir" || exit 1
for who in user author committer; do
  git config --replace-all "$who.name" "$4" || exit 1
  git config --replace-all "$who.email" "$5" || exit 1
done
git config --replace-all remote.origin.url "$6" || exit 1
git config --unset-all remote.origin.pushurl 2>/dev/null
git config --replace-all remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' || exit 1
git config --replace-all remote.pushDefault origin || exit 1
[ "$(git remote get-url --all origin)" = "$6" ] && [ "$(git remote get-url --push --all origin)" = "$6" ] \
  || refuse "has git configuration that sends origin elsewhere (remote.origin.url or remote.origin.pushurl set outside the clone, or a url.*.insteadOf or pushInsteadOf rule)"
"""
)

# Checks the clone's `branch` out at the seed, tracked files forced to the seed's, with
# `refs/remotes/origin/<branch>` as its upstream and `origin` as where it is pushed,
# whatever other refs or configuration the clone has.
# $1 the branch, $2 the seed.
_CHECKOUT = r"""
set -u
git checkout -q -f -B "$1" "$2" || exit 1
git config --replace-all "branch.$1.remote" origin || exit 1
git config --replace-all "branch.$1.merge" "refs/heads/$1" || exit 1
git config --replace-all "branch.$1.pushRemote" origin || exit 1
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
    name = _scratch_name()
    try:
        result = await _sh(
            target.sandbox,
            _CLONE,
            _shell_path(target.dir),
            _shell_path(source) if source else "",
            hub.base or "",
            member,
            f"{member}@inspect-swarm.invalid",
            ORIGIN_URL,
            name,
            user=target.user,
        )
    finally:
        if source and hub.base:
            await _remove(target.sandbox, target.user, name)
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
# each of the given commits, its `origin/*` refs' tips and its local branches' tips that
# it holds with their whole history after the base (every object, and no shallow
# boundary after the base), and the name of every `origin/*` ref, those whose target is
# missing included.
# $1 the base (empty without one), then the hub's branch tips.
_FETCH_PROBE = r"""
set -u
base=$1; shift
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
shallow=$(git rev-parse --git-path shallow) || exit 1
whole() {
  git rev-list --objects "$1" ${base:+--not "$base"} > /dev/null 2>&1 || return 1
  [ -s "$shallow" ] || return 0
  ! git rev-list "$1" ${base:+--not "$base"} | grep -qxF -f "$shallow"
}
tips=$(git for-each-ref --format='%(objectname)' refs/remotes/origin/ refs/heads/) || exit 1
for c in $(printf '%s\n' "$@" $tips | sort -u); do
  if git cat-file -e "$c^{commit}" 2>/dev/null && whole "$c"; then echo "have $c"; fi
done
git for-each-ref --format='ref %(refname)' refs/remotes/origin/ || exit 1
refs=$(git rev-parse --git-path refs/remotes/origin) || exit 1
if [ -d "$refs" ]; then
  (cd "$refs" && find . -type f) | while IFS= read -r f; do
    name=refs/remotes/origin/${f#./}
    if git check-ref-format "$name"; then echo "ref $name"; fi
  done
fi
"""

# Installs the pack, if any, refuses when the given tips still lack history after the
# base (a shallow boundary there), then makes the clone's `origin/*` exactly the refs
# given on stdin, as update-ref input: deletes the others first, so that a stale ref
# cannot block a new one's name, and writes every ref itself, never one a symbolic ref
# points to.
# $1 the pack (empty for none), $2 the base (empty without one), then the hub's tips.
_FETCH_APPLY = r"""
set -u
pack=$1 base=$2; shift 2
refs=$(cat)
if [ -n "$pack" ]; then git index-pack --stdin --fix-thin < "$pack" > /dev/null || exit 1; fi
shallow=$(git rev-parse --git-path shallow) || exit 1
git rev-list --objects "$@" ${base:+--not "$base"} > /dev/null || exit 1
if [ -s "$shallow" ] && git rev-list "$@" ${base:+--not "$base"} | grep -qxF -f "$shallow"; then
  echo "this clone's history is shallow after the shared repository's base commit, so it cannot hold the shared branches' history"
  exit 3
fi
printf '%s\n' "$refs" | grep '^delete ' | git update-ref --no-deref --stdin || exit 1
printf '%s\n' "$refs" | grep '^update ' | git update-ref --no-deref --stdin || exit 1
"""


# Brings every hub branch into the clone as `origin/<branch>`, with the objects it
# needs, and removes every other `origin/*` ref. Raises ToolError when the clone lacks
# the base or the history after it, or the transfer fails.
async def fetch(hub: Hub, target: GitTarget, tips: Mapping[str, str]) -> None:
    wants = sorted(set(tips.values()))
    probe = await _tool_sh(target, _FETCH_PROBE, hub.base or "", *wants, action="fetch")
    whole: set[str] = set()
    origin: set[str] = set()
    for kind, rest in _pairs(probe.stdout):
        if kind == "have" and _SHA1.fullmatch(rest):
            whole.add(rest)
        elif kind == "ref" and _ORIGIN_REF.fullmatch(rest):
            origin.add(rest)
    try:
        haves = await _commits_in(
            hub.git_dir, whole | ({hub.base} if hub.base else set())
        )
        need = [want for want in wants if want not in whole]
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
    except (_GitError, TimeoutError, OSError) as ex:
        raise ToolError(f"git_fetch failed: {ex}") from ex
    wanted = {f"refs/remotes/origin/{branch}" for branch in tips}
    refs = "".join(
        [
            *(f"delete {ref}\n" for ref in sorted(origin - wanted)),
            *(
                f"update refs/remotes/origin/{branch} {tip}\n"
                for branch, tip in tips.items()
            ),
        ]
    )
    name = _scratch_name()
    try:
        tmp = (
            await _mkscratch(target.sandbox, target.user, name, action="fetch")
            if _pack_count(pack)
            else None
        )
        if tmp is not None:
            await _tool_call(
                target.sandbox.write_file(f"{tmp}/fetch.pack", pack, user=target.user),
                "fetch",
            )
        await _tool_sh(
            target,
            _FETCH_APPLY,
            f"{tmp}/fetch.pack" if tmp else "",
            hub.base or "",
            *wants,
            input=refs,
            action="fetch",
        )
    finally:
        if _pack_count(pack):
            await _remove(target.sandbox, target.user, name)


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
  head=$(git symbolic-ref -q HEAD) || head=
  case $head in
    refs/heads/?*) branch=${head#refs/heads/} ;;
    *) echo "no branch is checked out in the clone; name the branch to push"; exit 3 ;;
  esac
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
# $1 the temporary directory's name, $2 the tip, then the hub commits the clone has.
_PUSH_PACK = (
    _SCRATCH_ROOT
    + r"""
set -u
root=$(scratch_root "") || { echo "no temporary directory: neither TMPDIR nor /tmp exists"; exit 1; }
tmp=$root/$1 tip=$2; shift 2
mkdir -m 700 "$tmp" || exit 1
echo "tmp $tmp"
{ echo "$tip"; for c in "$@"; do echo "^$c"; done; } \
  | git pack-objects -q --revs --stdout > "$tmp/push.pack" || exit 1
echo "size $(($(wc -c < "$tmp/push.pack")))"
"""
)


# Brings a member's branch (None for the one checked out in its clone) into the hub's
# object store and checks it, without moving any branch. What the push transfers stays
# in a quarantine object directory until every check has passed; then the history the
# checks covered, and nothing else the transfer held, enters the store, unless the push
# cannot fast-forward the branch. The caller commits the push: it moves the branch to
# the check's `new` only if the branch is still at `old` and the name still coexists
# with every hub branch. Raises ToolError naming the check the push failed, or the
# transfer's failure.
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
    quarantine: Path | None = None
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
                quarantine = await _quarantine(hub.root, pack, strict=True)
            except _GitError as ex:
                raise ToolError(
                    f"git_push was refused: git's object checks failed: {ex}"
                ) from ex
            if quarantine is None or not await _has_commit(
                hub.git_dir, tip, _objects_env(quarantine)
            ):
                raise ToolError(
                    "git_push was refused: the transfer did not hold the branch's tip."
                )
        env = _objects_env(quarantine)
        known = [*tips.values(), hub.seed]
        await _check_task_history(hub, tip, known, env)
        gitlink = await _gitlink(hub.git_dir, tip, known, env)
        if gitlink is not None:
            raise ToolError(
                f"git_push was refused: a commit's tree holds a submodule ({gitlink!r}), and submodules are not supported."
            )
        old = tips.get(name)
        if old is None:
            outcome: Literal["update", "up_to_date", "diverged"] = "update"
        elif tip == old:
            outcome = "up_to_date"
        elif await _is_ancestor(hub.git_dir, old, tip, env):
            outcome = "update"
        else:
            outcome = "diverged"
        if quarantine is not None and outcome == "update":
            await _promote(hub.root, quarantine, tip, known)
    except (_GitError, TimeoutError, OSError) as ex:
        raise ToolError(f"git_push failed: {ex}") from ex
    finally:
        if quarantine is not None:
            shutil.rmtree(quarantine, ignore_errors=True)
    return PushCheck(branch=name, old=old, new=tip, outcome=outcome)


# Refuses, without trusting the member's clone, a push that brings history from before
# the base. Every commit the hub holds has all its history down to the base or a root
# commit, so a push that brings any such history brings a root commit of the task's own
# history. When `path`'s repository holds every commit of that history, a new root it
# holds is from before the base and any other is a new history. When it is shallow, it
# cannot tell them apart, and a new root is refused.
async def _check_task_history(
    hub: Hub, tip: str, known: Sequence[str], env: Mapping[str, str] | None
) -> None:
    if hub.base is None:
        return
    roots = (
        (
            await _host_git(
                hub.git_dir,
                "rev-list",
                "--max-parents=0",
                tip,
                "--not",
                *known,
                env=env,
            )
        )
        .decode()
        .split()
    )
    if not roots:
        return
    result = await _tool_call(
        _sh(
            hub.sandbox,
            _HAS_COMMITS,
            _shell_path(hub.path),
            input="".join(f"{r}\n" for r in roots),
        ),
        "push",
    )
    lines = _lines(result.stdout)
    if not result.success or not lines or lines[0] not in ("true", "false"):
        raise ToolError(f"git_push failed: {_message(result)}")
    found = [line.split()[0] for line in lines[1:] if line.endswith(" commit")]
    if found:
        raise ToolError(_before_base(hub, found[0]))
    if lines[0] == "true":
        raise ToolError(
            f"git_push was refused: the branch's history starts at a new root commit, {roots[0]}, and the task's repository is shallow, so the channel cannot tell it from the task's own history before the shared repository's base {hub.base}. "
            f"Build the work on origin/{hub.branch} and push again."
        )


# Prints whether `path`'s repository is shallow, then each commit id on stdin that it
# holds, with its type.
# $1 path.
_HAS_COMMITS = r"""
set -u
git --git-dir="$1/.git" rev-parse --is-shallow-repository || exit 1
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
    name = _scratch_name()
    try:
        result = await _tool_sh(target, _PUSH_PACK, name, tip, *held, action="push")
        fields = _fields(result.stdout)
        tmp, size = fields.get("tmp", ""), fields.get("size", "")
        if not (tmp and size.isdigit()):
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
        await _remove(target.sandbox, target.user, name)


# The final write

# Writes the result into `path` as files only, from a new git directory outside it with
# `path` as its working tree, under no git environment variable or configuration but
# its own and git's defaults, and no hook or fsmonitor: sets the index to the seed's
# tree, then resets index and working tree to the result's, which writes only the paths
# that differ between them, and fails when a file the result deletes is still there
# (git only warns when it cannot remove one). The attributes that convert a file's
# content are the result's own, given in the git directory's `info/attributes`, which
# outranks any `.gitattributes` file in `path`. Every file and directory it creates is
# created without group or other write permission.
# $1 the temporary directory holding the pack and the attributes, $2 path, $3 the seed,
# $4 the result, $5 1 when `path`'s repository holds the base, whose objects the git
# directory borrows.
_FINAL = r"""
set -u
umask 022
tmp=$1 path=$2 seed=$3 result=$4
for v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 HOME="$tmp" \
  XDG_CONFIG_HOME="$tmp/xdg" GIT_DIR="$tmp/git" GIT_INDEX_FILE="$tmp/index"
git init -q --bare --template= --object-format=sha1 "$GIT_DIR" || exit 1
git config core.bare false || exit 1
mkdir -p "$GIT_DIR/info" || exit 1
cp "$tmp/attributes" "$GIT_DIR/info/attributes" || exit 1
if [ "$5" = 1 ]; then
  (cd "$path/.git/objects" && pwd -P) > "$GIT_DIR/objects/info/alternates" || exit 1
fi
git index-pack --stdin --fix-thin < "$tmp/result.pack" > /dev/null || exit 1
mkdir -p "$path" || exit 1
git read-tree "$seed" || exit 1
git -c core.hooksPath=/dev/null -c core.fsmonitor=false --work-tree="$path" \
  read-tree --reset -u "$seed" "$result" || exit 1
git diff-tree -r -z --name-only --no-renames --diff-filter=D "$seed" "$result" > "$tmp/deleted" || exit 1
cd "$path" || exit 1
xargs -0 sh -c 'for p; do
  if [ -L "$p" ] || { [ -e "$p" ] && [ ! -d "$p" ]; }; then echo "could not remove $p, which the result deletes" >&2; exit 1; fi
done' sh < "$tmp/deleted" || exit 1
"""

# the attributes that make git convert a file's content as it writes it
_CONVERSIONS = ("text", "eol", "crlf", "ident", "working-tree-encoding")


# Writes the paths that differ between the seed and `result` into the task's directory
# in the sample's default sandbox, as its default user, leaving everything else there
# as it was. Protected from cancellation and bounded by `timeout` instead, its cleanup
# included: a write cut short for any reason has failed, and raises RuntimeError.
async def final_write(hub: Hub, result: str, timeout: float) -> None:
    if result == hub.seed:
        return
    where = f"git channel: the final write into {hub.path!r} in the default sandbox"
    name = _scratch_name()
    deadline = anyio.current_time() + timeout
    with anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(timeout):
                await _final_write(hub, result, name)
        except TimeoutError as ex:
            raise RuntimeError(
                f"{where} did not finish within {timeout:g} seconds."
            ) from ex
        except Exception as ex:
            raise RuntimeError(f"{where} failed: {ex}") from ex
        finally:
            left = deadline - anyio.current_time()
            if left > 0:
                await _remove(
                    hub.sandbox, None, name, within=left, outside=_shell_path(hub.path)
                )


async def _final_write(hub: Hub, result: str, name: str) -> None:
    sandbox = hub.sandbox
    pack = await _host_git(
        hub.git_dir,
        "pack-objects",
        "-q",
        "--revs",
        "--thin",
        "--stdout",
        input=_revs([hub.seed, result], [hub.base] if hub.base else []),
        bounded=False,
    )
    attributes = await _result_attributes(hub, result)
    made = await _scratch(
        sandbox, None, name, timeout=_remaining(), outside=_shell_path(hub.path)
    )
    if not made.success:
        raise RuntimeError(_message(made))
    tmp = made.stdout.strip()
    await sandbox.write_file(f"{tmp}/result.pack", pack)
    await sandbox.write_file(f"{tmp}/attributes", attributes)
    written = await _sh(
        sandbox,
        _FINAL,
        tmp,
        _shell_path(hub.path),
        hub.seed,
        result,
        "1" if hub.base else "0",
        timeout=_remaining(),
    )
    if not written.success:
        raise RuntimeError(_message(written))


# The final write's `info/attributes`: every conversion attribute unspecified, then, for
# each path the write changes whose conversion attributes the result's own
# `.gitattributes` files specify, those attributes, matched to that path alone.
async def _result_attributes(hub: Hub, result: str) -> bytes:
    lines = [b"* " + b" ".join(b"!" + a.encode() for a in _CONVERSIONS) + b"\n"]
    changed = await _host_git(
        hub.git_dir,
        "diff-tree",
        "-r",
        "-z",
        "--name-only",
        hub.seed,
        result,
        bounded=False,
    )
    if not changed:
        return b"".join(lines)
    index = hub.root / f"attributes-{uuid.uuid4().hex}"
    env = {"GIT_INDEX_FILE": str(index), "GIT_ATTR_NOSYSTEM": "1"}
    try:
        await _host_git(hub.git_dir, "read-tree", result, env=env, bounded=False)
        output = await _host_git(
            hub.git_dir,
            "-c",
            f"core.attributesFile={os.devnull}",
            "check-attr",
            "--cached",
            "-z",
            "--stdin",
            *_CONVERSIONS,
            input=changed,
            env=env,
            bounded=False,
        )
    finally:
        index.unlink(missing_ok=True)
    fields = output.split(b"\0")
    specified: dict[bytes, list[bytes]] = {}
    for at in range(0, len(fields) - 2, 3):
        path, attribute, value = fields[at : at + 3]
        if value == b"set":
            setting = attribute
        elif value == b"unset":
            setting = b"-" + attribute
        elif value == b"unspecified":
            setting = b"!" + attribute
        else:
            setting = attribute + b"=" + value
        specified.setdefault(path, []).append(setting)
    for path, settings in specified.items():
        if any(not setting.startswith(b"!") for setting in settings):
            lines.append(_attribute_pattern(path) + b" " + b" ".join(settings) + b"\n")
    return b"".join(lines)


# an attributes pattern that matches one path from the top of the working tree, quoted
# so that any byte of the path is taken literally
def _attribute_pattern(path: bytes) -> bytes:
    pattern = b"/" + re.sub(rb"([*?\[\\])", rb"\\\1", path)
    quoted = bytearray(b'"')
    for byte in pattern:
        if byte in b'"\\':
            quoted += b"\\" + bytes([byte])
        elif byte < 0x20 or byte >= 0x7F:
            quoted += f"\\{byte:03o}".encode()
        else:
            quoted.append(byte)
    return bytes(quoted + b'"')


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
    target: GitTarget, script: str, *args: str, action: str, input: str | None = None
) -> ExecResult[str]:
    result = await _tool_call(
        _sh(
            target.sandbox,
            script,
            *args,
            user=target.user,
            cwd=target.dir,
            input=input,
        ),
        action,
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


# A temporary directory's name, unique to one transfer. The caller removes the
# directory by that name whatever happens, so that one made by a call that failed or
# was cancelled before it returned is removed too.
def _scratch_name() -> str:
    return f"inspect-swarm-{uuid.uuid4().hex}"


# makes the temporary directory `name`, outside the directory `outside` if given, and
# prints its path
async def _scratch(
    sandbox: SandboxEnvironment,
    user: str | None,
    name: str,
    timeout: int,
    outside: str = "",
) -> ExecResult[str]:
    return await _sh(
        sandbox,
        _SCRATCH_ROOT
        + 'r=$(scratch_root "$2") || { echo "no temporary directory outside $2"; exit 1; }\n'
        + 'mkdir -m 700 "$r/$1" && echo "$r/$1"',
        name,
        outside,
        user=user,
        timeout=timeout,
    )


async def _mkscratch(
    sandbox: SandboxEnvironment, user: str | None, name: str, *, action: str
) -> str:
    result = await _tool_call(_scratch(sandbox, user, name, _SANDBOX_TIMEOUT), action)
    if not result.success:
        raise ToolError(f"git_{action} failed: {_message(result)}")
    return result.stdout.strip()


# removes the temporary directory `name`, made outside the directory `outside` if
# given, best effort, within `within` seconds whatever cancels the caller
async def _remove(
    sandbox: SandboxEnvironment,
    user: str | None,
    name: str,
    within: float = _CLEANUP_TIMEOUT,
    outside: str = "",
) -> None:
    with anyio.move_on_after(within, shield=True):
        try:
            await _sh(
                sandbox,
                _SCRATCH_ROOT + 'r=$(scratch_root "$2") && rm -rf -- "$r/$1"',
                name,
                outside,
                user=user,
                timeout=max(1, math.ceil(within)),
            )
        except Exception:
            pass


# a path as a shell script's argument: a relative one starts with `./`, so that no
# command takes it for an option
def _shell_path(path: str) -> str:
    return path if path.startswith("/") else f"./{path}"


def _unreadable(action: str) -> ToolError:
    return ToolError(
        f"git_{action} failed: the clone's git reported its state in a form the channel cannot read."
    )


def _fields(stdout: str) -> dict[str, str]:
    return {kind: rest for kind, rest in _pairs(stdout)}


# each output line's first word and the rest of the line, exactly as git wrote it
def _pairs(stdout: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in _lines(stdout):
        kind, _, rest = line.partition(" ")
        pairs.append((kind, rest))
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
        GIT_ATTR_NOSYSTEM="1",
        LC_ALL="C",
    )
    env.update(extra or {})
    return env


# Runs git on the host. `bounded=False` leaves the command to the caller's deadline.
async def _host_git(
    git_dir: Path | None,
    *args: str,
    input: bytes | None = None,
    env: Mapping[str, str] | None = None,
    bounded: bool = True,
) -> bytes:
    cmd = ["git", *(["--git-dir", str(git_dir)] if git_dir else []), *args]
    with anyio.fail_after(_HOST_TIMEOUT if bounded else None):
        result = await anyio.run_process(
            cmd,
            input=input or None,
            stdin=None if input else subprocess.DEVNULL,
            check=False,
            env=_host_env(env),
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


# Indexes a pack into a new quarantine object directory beside the hub's store, which
# borrows the store's objects, with git's strict object checks when asked (which also
# refuse a pack naming an object neither holds). Returns the directory, or None for a
# pack of no objects. Git commands see the quarantined objects with `_objects_env()`;
# `_admit()` moves them into the store.
async def _quarantine(root: Path, pack: bytes, *, strict: bool) -> Path | None:
    if _pack_count(pack) == 0:
        return None
    quarantine = root / "incoming" / uuid.uuid4().hex
    try:
        (quarantine / "pack").mkdir(parents=True)
        (quarantine / "info").mkdir()
        objects = root / "hub.git" / "objects"
        (quarantine / "info" / "alternates").write_text(f"{objects}\n")
        stem = quarantine / "pack" / "incoming"
        stem.with_suffix(".pack").write_bytes(pack)
        output = await _host_git(
            root / "hub.git",
            "index-pack",
            *(["--strict"] if strict else []),
            "-o",
            str(stem.with_suffix(".idx")),
            str(stem.with_suffix(".pack")),
            env=_objects_env(quarantine),
        )
        # named as git names a pack, by its checksum
        name = output.decode().split()[-1]
        for suffix in (".pack", ".rev", ".idx"):
            if stem.with_suffix(suffix).exists():
                os.replace(
                    stem.with_suffix(suffix), stem.with_name(f"pack-{name}{suffix}")
                )
    except BaseException:
        shutil.rmtree(quarantine, ignore_errors=True)
        raise
    return quarantine


def _objects_env(quarantine: Path | None) -> dict[str, str] | None:
    return None if quarantine is None else {"GIT_OBJECT_DIRECTORY": str(quarantine)}


# Moves the packs in `packs` into the hub's store, each index last: git finds a pack
# by its index, so a move cut short leaves the store as it was.
def _admit(root: Path, packs: Path) -> None:
    store = root / "hub.git" / "objects" / "pack"
    for suffix in (".pack", ".rev", ".idx"):
        for file in packs.glob(f"pack-*{suffix}"):
            os.replace(file, store / file.name)


# Moves into the hub's store the quarantined objects of the history from `tip` that
# `known` does not reach, which the push's checks covered, and none of the others.
async def _promote(
    root: Path, quarantine: Path, tip: str, known: Sequence[str]
) -> None:
    checked = quarantine / "checked"
    checked.mkdir()
    await _host_git(
        root / "hub.git",
        "pack-objects",
        "-q",
        "--revs",
        "--local",
        str(checked / "pack"),
        input=_revs([tip], known),
        env=_objects_env(quarantine),
    )
    _admit(root, checked)


async def _has_commit(
    git_dir: Path, commit: str, env: Mapping[str, str] | None = None
) -> bool:
    return commit in await _commits_in(git_dir, [commit], env)


# the given ids that name commits in the hub's object store
async def _commits_in(
    git_dir: Path, ids: Iterable[str], env: Mapping[str, str] | None = None
) -> set[str]:
    ids = sorted(set(ids))
    if not ids:
        return set()
    output = await _host_git(
        git_dir,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        input="".join(f"{i}\n" for i in ids).encode(),
        env=env,
    )
    found: set[str] = set()
    for line in output.decode().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit":
            found.add(parts[0])
    return found


async def _is_ancestor(
    git_dir: Path, ancestor: str, commit: str, env: Mapping[str, str] | None = None
) -> bool:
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
        result = await anyio.run_process(
            cmd, stdin=subprocess.DEVNULL, check=False, env=_host_env(env)
        )
    if result.returncode not in (0, 1):
        raise _GitError(
            f"git merge-base: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.returncode == 0


# The name of the first gitlink entry in a tree reachable from `tip` and not from
# `known`, or None. Trees reachable from `known` were checked when they entered.
async def _gitlink(
    git_dir: Path,
    tip: str,
    known: Iterable[str],
    env: Mapping[str, str] | None = None,
) -> str | None:
    listed = await _host_git(
        git_dir,
        "rev-list",
        "--objects",
        "--no-object-names",
        "--filter=object:type=tree",
        tip,
        "--not",
        *sorted(set(known)),
        env=env,
    )
    if not listed.strip():
        return None
    contents = await _host_git(git_dir, "cat-file", "--batch", input=listed, env=env)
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
