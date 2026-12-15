import math
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

import anyio
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment, SandboxEnvironmentLimits
from inspect_ai.util._sandbox._framework_operation import framework_sandbox_operation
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

# a count a sandbox script reports, at most 15 digits
_NUMBER = re.compile(r"[0-9]{1,15}")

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
# its own temporary files, and is one the user running it can write in, which it and
# every directory above it are owned by root or that user and writable by no other user
# unless sticky, so that no other user can move what it holds. Fails, printing why each
# was not used, when neither is.
_SCRATCH_ROOT = r"""
scratch_root() {
  p= why=
  if [ -n "$1" ]; then p=$(cd "$1" 2>/dev/null && pwd -P) || p=; fi
  for d in "${TMPDIR:-/tmp}" /tmp; do
    if ! r=$(cd "$d" 2>/dev/null && pwd -P); then why="$why; $d is not a directory"; continue; fi
    if [ -n "$p" ]; then
      case $r/ in "${p%/}"/*) why="$why; $r lies inside the task's directory"; continue ;; esac
    fi
    if ! [ -w "$r" ] || ! [ -x "$r" ]; then why="$why; this user cannot write in $r"; continue; fi
    sa=$r
    while :; do
      if [ -z "$(find "$sa" -prune \( -user 0 -o -user "$(id -u)" \) \
        \( -perm -1000 -o ! \( -perm -0020 -o -perm -0002 \) \) -print)" ]; then
        why="$why; another user owns or can change $sa, which holds $r"
        continue 2
      fi
      [ "$sa" != / ] || break
      sa=$(dirname -- "$sa")
    done
    echo "$r"; return 0
  done
  echo "${why#; }"
  return 1
}
"""

# A shell function for the scripts that check a repository the channel uses, run in
# its working tree: prints the first git setting in effect there that the channel does
# not support, or nothing. The channel stages, clones and pushes as a plain repository
# does, so a task or member repository that changes how git stages, checks out or
# routes a push is refused at the start rather than reproduced.
_UNSUPPORTED = r"""
unsupported() {
  git rev-parse --absolute-git-dir > /dev/null || { echo "a git directory git cannot read"; return 0; }
  if [ "$(git config --type=bool core.sparseCheckout)" = true ] || [ "$(git config --type=bool index.sparse)" = true ]; then
    echo "a sparse checkout or sparse index (core.sparseCheckout or index.sparse)"
  elif git config --get-all core.worktree > /dev/null; then
    echo "a working tree elsewhere (core.worktree)"
  elif [ -n "$(git for-each-ref --count=1 refs/replace/)" ]; then
    echo "replacement objects (refs/replace/)"
  elif git config --get-all extensions.partialClone > /dev/null \
    || git config --name-only --get-regexp '^remote\..*\.promisor$' > /dev/null; then
    echo "a partial clone (extensions.partialClone or remote.<name>.promisor)"
  elif [ "$(git config --type=bool extensions.worktreeConfig)" = true ]; then
    echo "worktree-scoped configuration (extensions.worktreeConfig)"
  elif git config --name-only --get-regexp '^includeif\.' > /dev/null; then
    echo "conditional includes (includeIf)"
  elif git config --get-all core.fsmonitor > /dev/null; then
    echo "a file system monitor (core.fsmonitor)"
  # the index is read only once no file system monitor can run
  elif [ "$(git config --type=bool core.splitIndex)" = true ] || [ -n "$(git rev-parse --shared-index-path)" ]; then
    echo "a split index (core.splitIndex, or an index split with update-index --split-index)"
  elif git ls-files -t | grep -q '^S '; then
    echo "skip-worktree entries in the index (update-index --skip-worktree)"
  elif git config --get-all remote.origin.pushurl > /dev/null; then
    echo "a push URL for origin (remote.origin.pushurl)"
  elif git config --get-all remote.pushDefault > /dev/null \
    || git config --name-only --get-regexp '^branch\..*\.pushremote$' > /dev/null; then
    echo "a default push remote (remote.pushDefault or branch.<name>.pushRemote)"
  elif git config --get-all remote.origin.fetch \
    | grep -qvx '+\{0,1\}refs/heads/\([^:]*\):refs/remotes/origin/\1'; then
    echo "an origin fetch refspec that maps a branch to another name (one other than [+]refs/heads/<name>:refs/remotes/origin/<name>)"
  fi
}
"""

# the git environment variables that choose a repository, its objects or its index,
# cleared at the start of every script the channel runs in a sandbox
_UNSET_GIT_LOCATION = r"""
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_NAMESPACE GIT_SHALLOW_FILE \
  GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_NO_REPLACE_OBJECTS GIT_QUARANTINE_PATH \
  GIT_PREFIX GIT_CEILING_DIRECTORIES GIT_DISCOVERY_ACROSS_FILESYSTEM
"""

# Seeding

# Reads `path` and makes the seed, as the sandbox's default user, writing nothing in
# `path`: refuses a `path` inside a repository's own files, or one that is absent or not
# a repository's top level and lies inside a repository; with a commit checked out in
# `path`'s repository, the base is that commit, and the working tree is staged as
# `git add -A` stages it (ignore rules, the index's tracked paths and `path`'s own
# configuration honoured, its hooks and file system monitor not run), into a copy of
# the index and a temporary object directory outside `path` that reads the repository's
# objects; otherwise the files are staged as in a new repository. Refuses a repository
# whose settings the channel does not support, that has a clean filter configured, or
# whose HEAD names no commit it holds, and a `path` with a line break, as given or
# resolved. Packs the base and its whole tree, without its ancestors,
# and the seed's own objects. Prints `absent`, or the temporary directory, the base
# (empty without one), the seed and the pack's size. Git refreshes the timestamp of a
# repository object that staging would write again; it writes no file in `path`.
# $1 path, $2 the seed commit's message, $3 the temporary directory's name.
_SEED = (
    _SCRATCH_ROOT
    + _UNSUPPORTED
    + r"""
set -u
path=$1
refuse() { echo "$1"; exit 3; }
line_break="resolves to a path with a line break, which the git channel does not support"
case $path in *"
"*) refuse "$line_break" ;; esac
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
root=$(scratch_root "$path") || refuse "has no temporary directory: $root"
cd "$path" || exit 1
# the physical path, trailing line breaks included
here=$(pwd -P && echo x) || exit 1
here=${here%?x}
case $here in *"
"*) refuse "$line_break" ;; esac
base=
if [ $repo = 1 ]; then
  format=$(git --git-dir=.git rev-parse --show-object-format) || exit 1
  [ "$format" = sha1 ] || refuse "holds a repository whose object format is $format, and the git channel supports only SHA-1"
  setting=$(unsupported)
  [ -z "$setting" ] || refuse "holds a repository that uses $setting, which the git channel does not support"
  # a clean filter, such as Git LFS's, can write its own files in the repository
  if git config --name-only --get-regexp '^filter\..*\.(clean|process)$' > /dev/null; then
    refuse "holds a repository with a clean filter configured (filter.<driver>.clean or .process, as Git LFS sets), which the git channel does not support"
  fi
  if ! base=$(git --git-dir=.git rev-parse -q --verify 'HEAD^{commit}'); then
    # an unborn branch has no commit; any other HEAD must name one
    base=
    head=$(git --git-dir=.git symbolic-ref -q HEAD) && ! git --git-dir=.git rev-parse -q --verify "$head" > /dev/null \
      || refuse "holds a repository whose HEAD names no commit git can read"
  fi
fi
tmp=$root/$3
mkdir -m 700 "$tmp" || exit 1
echo "tmp $tmp"
mkdir -p "$tmp/objects/info" || exit 1
if [ -n "$base" ]; then
  printf '%s\n' "$here/.git/objects" > "$tmp/objects/info/alternates" || exit 1
  # with the index's own time, by which git tells which files to read again
  if [ -f .git/index ]; then cp -p .git/index "$tmp/index" || exit 1; fi
  export GIT_DIR="$here/.git"
else
  git init -q --bare --template= --object-format=sha1 "$tmp/git" || exit 1
  export GIT_DIR="$tmp/git"
fi
# new objects go to the temporary directory
export GIT_OBJECT_DIRECTORY="$tmp/objects" GIT_INDEX_FILE="$tmp/index" GIT_WORK_TREE="$here"
# the commands that read or write the index run no hook and no file system monitor,
# whatever else is configured: a command-line setting outranks every other
stage() { git -c core.hooksPath=/dev/null -c core.fsmonitor= "$@"; }
stage add -A || exit 1
tree=$(stage write-tree) || exit 1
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
        if _is_local(sandbox):
            # in the local sandbox the hub's files must not be among those it seeds from
            task = os.path.realpath(
                os.path.join(
                    sandbox.as_type(LocalSandboxEnvironment).directory.name, path
                )
            )
            if _inside(os.path.realpath(root), task):
                raise RuntimeError(
                    f"{where}: the host's temporary directory {str(root)!r} lies inside it; set TMPDIR to a directory outside it."
                )
        await _host_git(
            None,
            "init",
            "-q",
            "--bare",
            "--template=",
            "--object-format=sha1",
            str(root / "hub.git"),
        )
        hub_dir = root / "hub.git"
        await _host_git(hub_dir, "config", "gc.auto", "0")
        # as the sandbox's default user and from its default directory, whatever
        # identity the caller runs under, as the push's check of the task history does
        with framework_sandbox_operation():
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
                    empty = (
                        (await _host_git(hub_dir, "mktree", input=b"")).decode().strip()
                    )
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
                if not _NUMBER.fullmatch(fields.get("size", "")):
                    raise RuntimeError(
                        f"{where} could not seed the hub: {result.stdout}"
                    )
                size = int(fields["size"])
                if size > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE:
                    raise RuntimeError(
                        f"{where}: its base and seed transfer to the host as {size} bytes, over the sandbox's file-read limit of {SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR}."
                    )
                if not tmp:
                    raise RuntimeError(
                        f"{where} could not seed the hub: {result.stdout}"
                    )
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
# directory, which must keep its git directory there, use SHA-1 and hold the base, or a
# new one where there is neither base nor repository. Refuses a clone whose settings the channel does not support. Then
# sets the member's identity as author and committer, `origin`'s URL, which does not
# exist, and the standard mapping of its branches to `origin/*`; refuses a clone whose
# configuration sends `origin` anywhere else or gives commits another identity, or that
# has a ref in the way of `origin/*`, and a new shared clone where something already is.
# $1 the clone's directory, $2 the source (empty in a member's own sandbox), $3 the base
# (empty without one), $4 the member's name, $5 its email, $6 origin's URL, $7 the
# temporary directory's name.
_CLONE = (
    _SCRATCH_ROOT
    + _UNSUPPORTED
    + r"""
set -u
dir=$1 source=$2 base=$3
refuse() { echo "$1"; exit 3; }
if [ -n "$source" ]; then
  if [ -n "$base" ]; then
    src=$(cd "$source" && pwd -P) || exit 1
    root=$(scratch_root "") || { echo "no temporary directory: $root"; exit 1; }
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
    GIT_CONFIG_GLOBAL=$tmp/config git clone -q --shared --no-checkout --origin origin -- "$src" "$dir" || exit 1
  else
    if [ -e "$dir" ] && [ -n "$(ls -A "$dir")" ]; then
      refuse "already exists and is not an empty directory"
    fi
    git init -q --object-format=sha1 "$dir" || exit 1
  fi
elif [ -e "$dir/.git" ] || [ -L "$dir/.git" ]; then
  # the repository's own files lie in the clone's directory, never elsewhere
  { [ -d "$dir/.git" ] && [ ! -L "$dir/.git" ] && [ ! -e "$dir/.git/commondir" ]; } \
    || refuse "has a git repository whose files lie elsewhere (a .git that is a file or link, as a linked worktree or a separate git directory has), which the git channel does not support"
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
setting=$(unsupported)
[ -z "$setting" ] || refuse "has a git repository that uses $setting, which the git channel does not support"
for who in user author committer; do
  git config --replace-all "$who.name" "$4" || exit 1
  git config --replace-all "$who.email" "$5" || exit 1
done
git config --replace-all remote.origin.url "$6" || exit 1
git config --replace-all remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' || exit 1
[ "$(git remote get-url --all origin)" = "$6" ] && [ "$(git remote get-url --push --all origin)" = "$6" ] \
  || refuse "has git configuration that sends origin elsewhere (remote.origin.url set outside the clone, or a url.*.insteadOf or pushInsteadOf rule)"
for who in AUTHOR COMMITTER; do
  case $(git var "GIT_${who}_IDENT") in
    "$4 <$5> "*) ;;
    *) refuse "has git configuration or environment that gives commits another $(echo "$who" | tr A-Z a-z) than the member (an include, or GIT_${who}_NAME or GIT_${who}_EMAIL)" ;;
  esac
done
if git show-ref -q --verify refs/remotes/origin; then
  refuse "has a ref named refs/remotes/origin, which leaves no room for origin's branches"
fi
"""
)

# Checks the clone's `branch` out at the seed, tracked files forced to the seed's, with
# `refs/remotes/origin/<branch>` as its upstream, whatever other refs the clone has.
# Fails when git reports an error or warning, which it does without failing when it
# cannot remove a file, and refuses a clone where the branch is a symbolic ref or git
# resolves the upstream to another ref.
# $1 the branch, $2 the seed.
_CHECKOUT = r"""
set -u
if git symbolic-ref -q "refs/heads/$1" > /dev/null; then
  echo "refs/heads/$1 is a symbolic ref, which the git channel does not support"
  exit 3
fi
if ! errors=$(git checkout -q -f -B "$1" "$2" 2>&1 > /dev/null) \
  || printf '%s\n' "$errors" | grep -Eq '^(warning|error|fatal): '; then
  printf '%s\n' "$errors" >&2
  exit 1
fi
git config --replace-all "branch.$1.remote" origin || exit 1
git config --replace-all "branch.$1.merge" "refs/heads/$1" || exit 1
upstream=$(git rev-parse -q --verify --symbolic-full-name "$1@{upstream}") || upstream=
if [ "$upstream" != "refs/remotes/origin/$1" ]; then
  echo "git resolves the branch's upstream to ${upstream:-no ref}, not refs/remotes/origin/$1"
  exit 3
fi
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
    _check_local_path(target.sandbox, target.dir, where)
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

# The clone's commits most likely to be the hub's: those of its own and `origin/*`
# branches after the base, newest first, at most this many. A transfer leaves out
# what they reach.
_COMMON_COMMITS = 1000

# A shell function: prints the clone's commits of its own and `origin/*` branches after
# the base ($base), newest first, at most $1 of them.
_RECENT = r"""
recent() {
  git rev-list --max-count="$1" --branches --remotes=origin ${base:+--not "$base"} --
}
"""

# Reports what the clone holds of the hub: refuses when it lacks the base, then prints
# the hub's tips and the clone's recent commits that it holds with their whole history
# after the base (every object, and no shallow boundary after the base).
# $1 the base (empty without one), $2 the most recent commits to report, then the hub's
# branch tips.
_FETCH_PROBE = (
    _RECENT
    + r"""
set -u
base=$1 count=$2; shift 2
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
shallow=$(git rev-parse --git-path shallow) || exit 1
whole() {
  git rev-list --objects "$@" ${base:+--not "$base"} -- > /dev/null 2>&1 || return 1
  [ -s "$shallow" ] || return 0
  ! git rev-list "$@" ${base:+--not "$base"} -- | grep -qxF -f "$shallow"
}
held=$({ printf '%s\n' "$@"; recent "$count"; } \
  | git cat-file --batch-check='%(objectname) %(objecttype)' | sed -n 's/ commit$//p' | sort -u) || exit 1
[ -n "$held" ] || exit 0
if whole $held; then
  printf 'have %s\n' $held
else
  for c in $(printf '%s\n' "$@" $(git for-each-ref --format='%(objectname)' refs/remotes/origin/ refs/heads/) | sort -u); do
    if git cat-file -e "$c^{commit}" 2>/dev/null && whole "$c"; then echo "have $c"; fi
  done
fi
"""
)

# Installs the pack, if any, refuses when the base's objects or the history after it
# are incomplete (a shallow boundary after the base included), then makes the clone's
# `origin/*` exactly the refs given on stdin as `update` lines of update-ref input:
# deletes every other `origin/*` ref first, dangling ones included, so that a stale ref
# cannot block a new one's name, and writes every ref itself, never one a symbolic ref
# points to.
# $1 the pack (empty for none), $2 the base (empty without one), then the hub's tips.
_FETCH_APPLY = r"""
set -u
pack=$1 base=$2; shift 2
updates=$(cat)
if [ -n "$pack" ]; then git index-pack --stdin --fix-thin < "$pack" > /dev/null || exit 1; fi
if [ -n "$base" ] && ! git rev-list --objects --no-walk "$base" -- > /dev/null 2>&1; then
  echo "this clone lacks objects of the shared repository's base commit $base, so it cannot hold the shared branches"
  exit 3
fi
git rev-list --objects "$@" ${base:+--not "$base"} -- > /dev/null || exit 1
shallow=$(git rev-parse --git-path shallow) || exit 1
if [ -s "$shallow" ] && git rev-list "$@" ${base:+--not "$base"} -- | grep -qxF -f "$shallow"; then
  echo "this clone's history is shallow after the shared repository's base commit, so it cannot hold the shared branches' history"
  exit 3
fi
wanted=$(printf '%s\n' "$updates" | sed -n 's/^update \([^ ]*\) .*/\1/p')
# a pattern no ref name matches, when there are none
wanted=${wanted:-//}
loose=$(git rev-parse --git-path refs/remotes/origin) || exit 1
{
  GIT_REF_PARANOIA=1 git for-each-ref --format='%(refname)' refs/remotes/origin/ || exit 1
  if [ -d "$loose" ]; then
    (cd "$loose" && find . ! -type d) | while IFS= read -r f; do
      name=refs/remotes/origin/${f#./}
      if git check-ref-format "$name"; then printf '%s\n' "$name"; fi
    done
  fi
} | sort -u | grep -vxF -f /dev/fd/3 3<<WANTED | sed 's/^/delete /' | git update-ref --no-deref --stdin || exit 1
$wanted
WANTED
printf '%s\n' "$updates" | git update-ref --no-deref --stdin || exit 1
"""


# Brings every hub branch into the clone as `origin/<branch>`, with the objects it
# lacks, and removes every other `origin/*` ref. Raises ToolError when the clone lacks
# the base, its objects or the history after it, or the transfer fails, and ValueError
# given no branches.
async def fetch(hub: Hub, target: GitTarget, tips: Mapping[str, str]) -> None:
    if not tips:
        raise ValueError("git channel: a fetch needs the hub's branches; it got none.")
    wants = sorted(set(tips.values()))
    probe = await _tool_sh(
        target,
        _FETCH_PROBE,
        hub.base or "",
        str(_COMMON_COMMITS),
        *wants,
        action="fetch",
    )
    whole = {
        rest
        for kind, rest in _pairs(probe.stdout)
        if kind == "have" and _SHA1.fullmatch(rest)
    }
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
    updates = "".join(
        f"update refs/remotes/origin/{branch} {tip}\n" for branch, tip in tips.items()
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
            input=updates,
            action="fetch",
        )
    finally:
        if _pack_count(pack):
            await _remove(target.sandbox, target.user, name)


# Push

# Reports what a push of the clone's branch would transfer: refuses when the clone lacks
# the base or has no such branch, then prints the branch, its tip, which of the given hub
# commits the clone has, the number of commits the hub lacks and the commits they build
# on (the boundary), and the clone's recent commits, which the hub may hold too.
# $1 the base (empty without one), $2 the branch (empty for the checked-out one), $3 the
# most recent commits to report, then the hub commits to measure against.
_PUSH_PROBE = (
    _RECENT
    + r"""
set -u
base=$1 branch=$2 count=$3; shift 3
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
# the branch's own ref, never another that git's revision rules would also accept
ref=$(git show-ref --verify -s "refs/heads/$branch" 2>/dev/null) \
  && tip=$(git rev-parse -q --verify "$ref^{commit}") \
  || { echo "the clone has no branch named $branch"; exit 3; }
echo "branch $branch"
echo "tip $tip"
not=
for c in "$@"; do
  if git cat-file -e "$c^{commit}" 2>/dev/null; then echo "have $c"; not="$not ^$c"; fi
done
out=$(git rev-list --boundary "$tip" $not --) || exit 1
echo "new $(printf '%s\n' "$out" | grep -c '^[^-]')"
printf '%s\n' "$out" | sed -n 's/^-/boundary /p'
recent "$count" | sed 's/^/common /' || exit 1
"""
)

# Packs the commits from the tip that the hub commits on stdin do not reach, with their
# objects, into a new temporary directory. Prints the directory and the pack's size.
# $1 the temporary directory's name, $2 the tip.
_PUSH_PACK = (
    _SCRATCH_ROOT
    + r"""
set -u
root=$(scratch_root "") || { echo "no temporary directory: $root"; exit 1; }
tmp=$root/$1 tip=$2
mkdir -m 700 "$tmp" || exit 1
echo "tmp $tmp"
{ echo "$tip"; sed 's/^/^/'; } | git pack-objects -q --revs --stdout > "$tmp/push.pack" || exit 1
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
        str(_COMMON_COMMITS),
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
    common = [rest for kind, rest in pairs if kind == "common"]
    if not (
        _SHA1.fullmatch(tip)
        and _NUMBER.fullmatch(new)
        and all(_SHA1.fullmatch(c) for c in [*boundary, *common])
    ):
        raise _unreadable("push")
    quarantine: Path | None = None
    try:
        present = await _commits_in(hub.git_dir, [tip, *boundary, *common])
        for commit in boundary:
            if commit not in present:
                raise ToolError(_before_base(hub, commit))
        if tip not in present:
            if int(new) == 0:
                # the tip is reachable from the base but is not the base
                raise ToolError(_before_base(hub, tip))
            shared = sorted({*held, *(c for c in common if c in present)})
            pack = await _push_pack(target, tip, shared)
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
    # as the sandbox's default user and from its default directory, as the seed was
    # made, whatever identity the member's tool call runs under
    with framework_sandbox_operation():
        result = await _tool_call(
            _sh(
                hub.sandbox,
                _HAS_COMMITS,
                _shell_path(hub.path),
                input="".join(f"{r}\n" for r in roots),
                env=_trusted_env(hub.sandbox),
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
        result = await _tool_sh(
            target,
            _PUSH_PACK,
            name,
            tip,
            input="".join(f"{c}\n" for c in held),
            action="push",
        )
        fields = _fields(result.stdout)
        tmp, size = fields.get("tmp", ""), fields.get("size", "")
        if not (tmp and _NUMBER.fullmatch(size)):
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
        await _remove(target.sandbox, target.user, name, cwd=target.dir)


# The final write

# Writes the result into `path` as files only, from a new git directory outside it with
# `path` as its working tree, under no git environment variable or configuration but
# its own and git's defaults (so no hook, filter or fsmonitor): sets the index to the
# seed's tree, then resets index and working tree to the result's, which writes only
# the paths that differ between them. A result file where `path` has a directory
# replaces the directory, with whatever it holds. Fails when git reports any error or
# warning but one about a malformed attributes file, which it does without failing when
# it cannot remove a file or convert one, and when an entry
# the result deletes is still there or cannot be inspected; a directory is left there
# only where the result has one. The attributes that convert a file's content are the
# result's own, given in the git directory's `info/attributes`, which outranks any
# `.gitattributes` file in `path`. Every file and directory it creates is created
# without group or other write permission.
# $1 the temporary directory holding the pack and the attributes, $2 path, $3 the seed's
# tree, $4 the result's tree, $5 1 when `path`'s repository holds the base, whose
# objects the git directory borrows.
_FINAL = r"""
set -u
umask 022
tmp=$1 path=$2 seed=$3 result=$4
for v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export LC_ALL=C GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 \
  HOME="$tmp" XDG_CONFIG_HOME="$tmp/xdg" GIT_DIR="$tmp/git" GIT_INDEX_FILE="$tmp/index" \
  RESULT="$result"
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
# Git reports a malformed attributes file, in the result or only in path, without
# failing; the git directory's own attributes outrank every such file, so those reports
# alone do not fail the write.
if ! git --work-tree="$path" read-tree --reset -u "$seed" "$result" 2> "$tmp/errors" \
  || grep -Evx \
    -e '.+ is not a valid attribute name: .+:[0-9]+' \
    -e '\[attr\].* not allowed: .+:[0-9]+' \
    -e '(warning: )?Negative patterns are ignored in git attributes' \
    -e "Use '\\\\!' for literal leading exclamation\." \
    -e 'warning: ignoring overly (long attributes line|large gitattributes (file|blob)) .+' \
    "$tmp/errors" > /dev/null; then
  cat "$tmp/errors" >&2
  exit 1
fi
git diff-tree -r -z --name-only --no-renames --diff-filter=D "$seed" "$result" > "$tmp/deleted" || exit 1
cd "$path" || exit 1
xargs -0 sh -c "$GONE" sh < "$tmp/deleted" || exit 1
"""

# Checks that each path given, which the result deletes, is gone from the working tree
# in the current directory: walks down to it, never through a symbolic link, and fails
# on a directory it cannot search, on the entry itself, on a directory there that is
# not one the result has, or on a symbolic link above it that is not one the result
# has. An ancestor that is absent, a file or such a link means the entry is gone.
# $RESULT is the result.
_GONE = r"""
for p; do
  dir=. rest=$p
  while :; do
    if [ ! -x "$dir" ]; then
      echo "could not check that $p, which the result deletes, is gone: $dir cannot be searched" >&2
      exit 1
    fi
    case $rest in
      */*) entry=$dir/${rest%%/*} rest=${rest#*/} ;;
      *) entry=$dir/$rest rest= ;;
    esac
    if [ -n "$rest" ]; then
      if [ -L "$entry" ] \
        && [ "$(git --literal-pathspecs ls-tree "$RESULT" -- "${entry#./}" | cut -c1-7)" != "120000 " ]; then
        echo "could not remove $p, which the result deletes: ${entry#./} is a symbolic link the result does not have" >&2
        exit 1
      fi
      if [ -L "$entry" ] || [ ! -d "$entry" ]; then break; fi
      dir=$entry
      continue
    fi
    if [ -L "$entry" ] || { [ -e "$entry" ] && [ ! -d "$entry" ]; }; then
      echo "could not remove $p, which the result deletes" >&2
      exit 1
    fi
    if [ -d "$entry" ] && [ "$(git cat-file -t "$RESULT:$p" 2>/dev/null)" != tree ]; then
      echo "a directory is at $p, which the result deletes" >&2
      exit 1
    fi
    break
  done
done
"""

# The search path of the commands whose work or answer the host relies on in a sandbox
# other than the local one, whose default user may differ from its members: the
# standard system directories, never one from the image's own search path.
_TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _trusted_env(sandbox: SandboxEnvironment) -> dict[str, str]:
    return {} if _is_local(sandbox) else {"PATH": _TRUSTED_PATH}


# the attributes that make git convert a file's content as it writes it
_CONVERSIONS = ("text", "eol", "crlf", "ident", "working-tree-encoding")

# a conversion attribute given, as its value, a word check-attr also uses for an
# attribute's state, so that its output cannot tell the two apart
_STATE_VALUE = re.compile(
    rb"(?:"
    + b"|".join(re.escape(a.encode()) for a in _CONVERSIONS)
    + rb")=(?:set|unset|unspecified)"
)

# the start of an attributes line's quoted pattern, as git reads it
_QUOTED_PATTERN = re.compile(rb'"(?:[^"\\]|\\.)*"')


# Writes the paths that differ between the seed and `result` into the task's directory
# in the sample's default sandbox, as its default user, leaving everything else there
# as it was. Protected from cancellation and bounded by `timeout` instead, its cleanup
# included: a write cut short for any reason has failed, and raises RuntimeError, while
# a cleanup cut short leaves its temporary directory behind and fails nothing. The
# bound ends the call, once the sandbox provider has returned from the command it was
# running; that command may still be running then.
async def final_write(hub: Hub, result: str, timeout: float) -> None:
    if result == hub.seed:
        return
    where = f"git channel: the final write into {hub.path!r} in the default sandbox"
    # the path may have changed since the seed
    _check_local_path(hub.sandbox, hub.path, where)
    name = _scratch_name()
    env = _trusted_env(hub.sandbox)
    deadline = anyio.current_time() + timeout
    # as the sandbox's default user and from its default directory, as the seed was
    # made, whatever identity the caller runs under
    with framework_sandbox_operation(), anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(timeout):
                await _final_write(hub, result, name, env)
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
                    hub.sandbox,
                    None,
                    name,
                    within=left,
                    outside=_shell_path(hub.path),
                    env=env,
                )


async def _final_write(hub: Hub, result: str, name: str, env: dict[str, str]) -> None:
    sandbox = hub.sandbox
    seed_tree, result_tree = (
        (
            await _host_git(
                hub.git_dir,
                "rev-parse",
                f"{hub.seed}^{{tree}}",
                f"{result}^{{tree}}",
                bounded=False,
            )
        )
        .decode()
        .split()
    )
    if seed_tree == result_tree:
        return
    await _check_case_renames(hub, result)
    # the two trees' objects that the base's tree does not hold, and no commit
    pack = await _host_git(
        hub.git_dir,
        "pack-objects",
        "-q",
        "--revs",
        "--thin",
        "--stdout",
        input=_revs(
            [seed_tree, result_tree], [f"{hub.base}^{{tree}}"] if hub.base else []
        ),
        bounded=False,
    )
    attributes = await _result_attributes(hub, result)
    made = await _scratch(
        sandbox,
        None,
        name,
        timeout=_remaining(),
        outside=_shell_path(hub.path),
        env=env,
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
        seed_tree,
        result_tree,
        "1" if hub.base else "0",
        env={**env, "GONE": _GONE},
        timeout=_remaining(),
    )
    if not written.success:
        raise RuntimeError(_message(written))


# Raises RuntimeError when the result has a path the seed does not that differs only in
# letter case or Unicode normalization from another path the seed or the result has:
# on a file system that ignores those, as macOS's usually does, the two name one entry.
async def _check_case_renames(hub: Hub, result: str) -> None:
    seed, kept = [await _tree_paths(hub, tree) for tree in (hub.seed, result)]
    folded: dict[str, list[str]] = {}
    for name in sorted(seed | kept):
        folded.setdefault(_folded(name), []).append(name)
    for name in sorted(kept - seed):
        other = next((o for o in folded[_folded(name)] if o != name), None)
        if other is None:
            continue
        old = other.encode(errors="surrogateescape").decode(errors="replace")
        new = name.encode(errors="surrogateescape").decode(errors="replace")
        if other in kept:
            raise RuntimeError(
                f"the result adds {new!r} beside {old!r}, which differs from it only in letter case or Unicode normalization, and the final write does not support that."
            )
        raise RuntimeError(
            f"the result renames {old!r} to {new!r}, a change of letter case or Unicode normalization only, which the final write does not support."
        )


# a path as a file system that ignores letter case and Unicode normalization sees it
def _folded(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


# every path of `tree`, its directories included
async def _tree_paths(hub: Hub, tree: str) -> set[str]:
    names = await _host_git(
        hub.git_dir, "ls-tree", "-r", "-t", "-z", "--name-only", tree, bounded=False
    )
    return {
        name.decode(errors="surrogateescape") for name in names.split(b"\0") if name
    }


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
    await _check_attribute_values(hub, result)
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


# Raises RuntimeError when one of the result's `.gitattributes` files gives a conversion
# attribute a value `_result_attributes()` would read as a state: in an attribute of a
# line, after its pattern or macro name, never in a comment or a pattern.
async def _check_attribute_values(hub: Hub, result: str) -> None:
    entries = await _host_git(hub.git_dir, "ls-tree", "-r", "-z", result, bounded=False)
    for entry in entries.split(b"\0"):
        info, _, path = entry.partition(b"\t")
        fields = info.split()
        if (
            len(fields) != 3
            or fields[1] != b"blob"
            or path.rsplit(b"/", 1)[-1] != b".gitattributes"
        ):
            continue
        content = await _host_git(
            hub.git_dir, "cat-file", "blob", fields[2].decode(), bounded=False
        )
        # git skips a byte-order mark at the start of the file
        content = content.removeprefix(b"\xef\xbb\xbf")
        for attribute in (
            a for line in content.split(b"\n") for a in _attributes(line)
        ):
            if _STATE_VALUE.fullmatch(attribute):
                raise RuntimeError(
                    f"the result's {path.decode(errors='replace')} gives {attribute.decode()}, a value the final write cannot tell from the attribute's state; remove it or give another value."
                )


# the attributes an attributes file's line gives, as git splits it: none for a blank
# line or a comment, else the words after its pattern (quoted, or else up to the first
# blank) or its macro's name
def _attributes(line: bytes) -> list[bytes]:
    line = line.strip(b" \t\r")
    if not line or line.startswith(b"#"):
        return []
    quoted = _QUOTED_PATTERN.match(line)
    blank = re.search(rb"[ \t\r]", line)
    rest = line[quoted.end() :] if quoted else line[blank.end() :] if blank else b""
    words = rest.strip(b" \t\r")
    return re.split(rb"[ \t\r]+", words) if words else []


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
        ["sh", "-c", _UNSET_GIT_LOCATION + script, "sh", *args],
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
# prints its path, with `env` added to the environment
async def _scratch(
    sandbox: SandboxEnvironment,
    user: str | None,
    name: str,
    timeout: int,
    outside: str = "",
    env: dict[str, str] | None = None,
) -> ExecResult[str]:
    return await _sh(
        sandbox,
        _SCRATCH_ROOT
        + 'r=$(scratch_root "$2") || { echo "no temporary directory: $r"; exit 1; }\n'
        + 'mkdir -m 700 "$r/$1" && echo "$r/$1"',
        name,
        outside,
        user=user,
        env=env,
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
# given and from the working directory `cwd`, with `env` added to the environment, best
# effort, within `within` seconds whatever cancels the caller
async def _remove(
    sandbox: SandboxEnvironment,
    user: str | None,
    name: str,
    within: float = _CLEANUP_TIMEOUT,
    outside: str = "",
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> None:
    with anyio.move_on_after(within, shield=True):
        try:
            await _sh(
                sandbox,
                _SCRATCH_ROOT + 'r=$(scratch_root "$2") && rm -rf -- "${r:?}/${1:?}"',
                name,
                outside,
                user=user,
                cwd=cwd,
                env=env,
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


# Moves the packs in `packs` into the hub's store, each index last (git finds a pack by
# its index), keeping any file of the same name the store already has: a pack's name
# is its checksum. A move that fails takes back the files it had moved, so the store is
# left as it was.
def _admit(root: Path, packs: Path) -> None:
    store = root / "hub.git" / "objects" / "pack"
    moved: list[Path] = []
    try:
        for suffix in (".pack", ".rev", ".idx"):
            for file in sorted(packs.glob(f"pack-*{suffix}")):
                target = store / file.name
                if not target.exists():
                    os.replace(file, target)
                    moved.append(target)
    except BaseException:
        for target in moved:
            target.unlink(missing_ok=True)
        raise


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
