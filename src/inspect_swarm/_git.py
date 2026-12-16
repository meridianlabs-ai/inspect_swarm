import math
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal, TypeVar

import anyio
from inspect_ai.tool import ToolError
from inspect_ai.util import ExecResult, SandboxEnvironment, SandboxEnvironmentLimits
from inspect_ai.util._sandbox._framework_operation import framework_sandbox_operation
from inspect_ai.util._sandbox._privileged import SYSTEM_PATH, privileged_shell
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

from ._channel.filesystem import _inside  # pyright: ignore[reportPrivateUsage]
from ._isolation import (
    _is_local,  # pyright: ignore[reportPrivateUsage]
    _lines,  # pyright: ignore[reportPrivateUsage]
    _message,  # pyright: ignore[reportPrivateUsage]
)

# The shared repository (the hub), the transfers between it and sandboxes, the intake
# of pushes and the final write into the task's directory. The hub is a bare repository
# in the swarm's host process. Commits cross between it and a sandbox as packs: into a
# sandbox as a command's input, and out of one as a file the host reads, within
# Inspect's limit on reading a sandbox's file. During the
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
# In the task's default sandbox (`default`), where the channel runs its commands as the
# sandbox's default user, git must be in the system directories, the only ones those
# commands search.
async def check_sandbox_git(
    sandbox: SandboxEnvironment,
    name: str,
    user: str | None = None,
    *,
    default: bool = False,
) -> None:
    script = "command -v git >/dev/null 2>&1 || exit 3; git --version"
    failure = f"git channel: could not run git in sandbox {name!r}"
    result = await _start_call(
        _default_sh(sandbox, script) if default else _sh(sandbox, script, user=user),
        failure,
    )
    if result.returncode == _REFUSED:
        where = f" in the system directories ({SYSTEM_PATH})" if default else ""
        raise RuntimeError(
            f"git channel: git is not installed in sandbox {name!r}{where}."
        )
    if not result.success:
        raise RuntimeError(f"{failure}: {_message(result)}")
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
  elif git config --get-all extensions.partialClone > /dev/null \
    || git config --name-only --get-regexp '^remote\..*\.promisor$' > /dev/null; then
    echo "a partial clone (extensions.partialClone or remote.<name>.promisor)"
  elif [ -n "$(git for-each-ref --count=1 --format='%(refname)' refs/replace/)" ]; then
    echo "replacement objects (refs/replace/)"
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
  elif specs=$(git config --get-all remote.origin.fetch) \
    && [ "$specs" != '+refs/heads/*:refs/remotes/origin/*' ] \
    && ! { [ "$(printf '%s\n' "$specs" | wc -l)" -eq 1 ] \
      && printf '%s\n' "$specs" | grep -qx '+\{0,1\}refs/heads/\([^:*]*\):refs/remotes/origin/\1'; }; then
    echo "an origin fetch refspec other than the default or one for a single branch under its own name ([+]refs/heads/<name>:refs/remotes/origin/<name>)"
  fi
}
"""

# The start of every script the channel runs in a sandbox: clears the git environment
# variables that choose a repository, its objects, its index or the file git config
# writes, and fixes the locale, so that git's messages, which some scripts read, and
# letter case are the same in every sandbox.
_PROLOGUE = r"""
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_NAMESPACE GIT_SHALLOW_FILE \
  GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_NO_REPLACE_OBJECTS GIT_QUARANTINE_PATH \
  GIT_PREFIX GIT_CEILING_DIRECTORIES GIT_DISCOVERY_ACROSS_FILESYSTEM GIT_CONFIG
LC_ALL=C
export LC_ALL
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
# whose settings the channel does not support or whose HEAD names no commit it holds, a
# file that staging would pass through a configured clean filter, and a `path` with a
# line break, as given or resolved; fails when git cannot tell whether a repository
# holds `path`, and when git reports anything as it stages. Packs the base and its whole tree, without its ancestors,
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
elif top=$(git -C "$probe" rev-parse --show-toplevel 2>&1); then
  refuse "lies inside the git repository at $top but is not its top level"
else
  # only git's word that no repository holds it makes it a plain directory
  case $top in
    "fatal: not a git repository"*) ;;
    *) echo "could not tell whether it lies inside a git repository: $top" >&2; exit 1 ;;
  esac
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
message=$2
# The commands that read or write the index, given these settings, run no hook and no
# file system monitor, whatever else is configured: a setting given to git itself
# outranks every other.
set -- -c core.hooksPath=/dev/null -c core.fsmonitor=
# Nor do they warn about line endings, so that any other report fails the staging,
# unless the repository has git refuse what it would otherwise warn about.
[ "$(git config --type=bool core.safecrlf 2> /dev/null)" = true ] || set -- "$@" -c core.safecrlf=false
# A clean filter, such as Git LFS's, can write files of its own, in the repository or
# elsewhere: each one configured with a command is turned off and required, so that
# staging fails on a file git would pass through it, and on no other.
filters=$(git config --name-only --get-regexp '^filter\..*\.(clean|process)$' | sed 's/^filter\.\(.*\)\.[^.]*$/\1/' | sort -u)
export no_filter= filter_required=true
while IFS= read -r f; do
  [ -n "$f" ] || continue
  # git runs no driver whose commands are empty
  [ -n "$(git config --get "filter.$f.clean")$(git config --get "filter.$f.process")" ] || continue
  set -- "$@" --config-env="filter.$f.clean=no_filter" \
    --config-env="filter.$f.process=no_filter" --config-env="filter.$f.required=filter_required"
done <<EOF
$filters
EOF
# git reports some files it cannot read without failing
if ! git "$@" add -A --no-warn-embedded-repo 2> "$tmp/errors" || [ -s "$tmp/errors" ]; then
  filter=$(sed -n "s/^fatal: .*: clean filter '\(.*\)' failed$/\1/p" "$tmp/errors" | head -n 1)
  [ -z "$filter" ] || refuse "has files whose attributes select the clean filter $filter (as Git LFS's do), which the git channel does not support"
  cat "$tmp/errors" >&2
  exit 1
fi
tree=$(git "$@" write-tree) || exit 1
if [ -n "$base" ] && [ "$tree" = "$(git rev-parse "$base^{tree}")" ]; then
  seed=$base
elif [ -n "$base" ]; then
  seed=$(git commit-tree "$tree" -p "$base" -m "$message") || exit 1
else
  seed=$(git commit-tree "$tree" -m "$message") || exit 1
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
# seed it or git on the host fails.
async def seed_hub(sandbox: SandboxEnvironment, path: str, branch: str) -> Hub:
    where = f"git channel: {path!r} in the default sandbox"
    _check_local_path(sandbox, path, where)
    try:
        root = Path(tempfile.mkdtemp(prefix="inspect-swarm-hub-"))
    except OSError as ex:
        raise RuntimeError(
            f"{where}: the host could not make a directory for the hub: {type(ex).__name__}: {ex}"
        ) from ex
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
        failure = f"{where} could not seed the hub"
        name = _scratch_name()
        try:
            result = await _start_call(
                _default_sh(
                    sandbox,
                    _SEED,
                    _shell_path(path),
                    _SEED_MESSAGE,
                    name,
                    env=_SWARM_IDENT,
                ),
                failure,
            )
            if result.returncode == _REFUSED:
                raise RuntimeError(f"{where} {_message(result)}.")
            fields = _fields(result.stdout)
            tmp = fields.get("tmp")
            if not result.success:
                raise RuntimeError(f"{failure}: {_message(result)}")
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
            if not _NUMBER.fullmatch(fields.get("size", "")):
                raise RuntimeError(f"{failure}: {result.stdout}")
            size = int(fields["size"])
            if size > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE:
                raise RuntimeError(
                    f"{where}: its base and seed transfer to the host as {size} bytes, over the sandbox's file-read limit of {SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR}."
                )
            if not tmp:
                raise RuntimeError(f"{failure}: {result.stdout}")
            # as the sandbox's default user, who made the file, whatever identity the
            # caller runs under
            with framework_sandbox_operation():
                pack = await _start_call(
                    sandbox.read_file(f"{tmp}/seed.pack", text=False), failure
                )
        finally:
            await _remove(sandbox, None, name, outside=_shell_path(path), default=True)
        if base is not None:
            (hub_dir / "shallow").write_text(f"{base}\n")
        # the hub is new, and is discarded if the seed fails
        await _host_git(hub_dir, "index-pack", "--stdin", input=pack)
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
    except (_GitError, TimeoutError, OSError) as ex:
        shutil.rmtree(root, ignore_errors=True)
        raise RuntimeError(
            f"{where}: git on the host could not seed the hub: {type(ex).__name__}: {ex}"
        ) from ex
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


# a sandbox call made as the swarm starts: any failure of the call is a RuntimeError
# that starts with `failure`, which names the sandbox and what failed
async def _start_call(call: Awaitable[_T], failure: str) -> _T:
    try:
        return await call
    except Exception as ex:
        raise RuntimeError(f"{failure}: {type(ex).__name__}: {ex}") from ex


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
dir=$1 source=$2 base=$3 checked=0
refuse() { echo "$1"; exit 3; }
# git drops some characters from a name, so the member's must be one it keeps
case $(cd / && GIT_AUTHOR_NAME=$4 GIT_AUTHOR_EMAIL=$5 git var GIT_AUTHOR_IDENT 2> /dev/null) in
  "$4 <$5> "*) ;;
  *) refuse "cannot give commits the member's name $4 as it is: git drops < and > from a name, and some punctuation and spaces from its ends" ;;
esac
check_settings() {
  setting=$(unsupported)
  [ -z "$setting" ] || refuse "has a git repository that uses $setting, which the git channel does not support"
}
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
    # the clone writes its refs running no hook, as every later ref write does
    GIT_CONFIG_GLOBAL=$tmp/config git -c core.hooksPath=/dev/null clone -q --shared --no-checkout --origin origin -- "$src" "$dir" || exit 1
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
  # git reads that .git, not a repository around the directory
  d=$(cd "$dir" && pwd -P) || exit 1
  [ "$(git -C "$dir" rev-parse --absolute-git-dir 2> /dev/null)" = "$d/.git" ] \
    || refuse "has a .git directory that git does not read as a repository"
  format=$(git -C "$dir" rev-parse --show-object-format) || exit 1
  [ "$format" = sha1 ] || refuse "has a git repository whose object format is $format, and the git channel supports only SHA-1"
  # before any object lookup, which a partial clone could pass to its remote
  (cd "$dir" && check_settings) || exit
  checked=1
  echo reused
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
[ $checked = 1 ] || check_settings
for who in user author committer; do
  git config --replace-all "$who.name" "$4" || exit 1
  git config --replace-all "$who.email" "$5" || exit 1
done
git config --replace-all remote.origin.url "$6" || exit 1
git config --replace-all remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' || exit 1
[ "$(git config --get-all remote.origin.fetch)" = '+refs/heads/*:refs/remotes/origin/*' ] \
  || refuse "has git configuration outside the clone that adds an origin fetch refspec (remote.origin.fetch)"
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
# Writes every tracked file again, with its executable bit, whatever the index recorded
# of the file before: the index's entries are kept and their file data cleared. Git
# writes each file as its checkout does, line-ending and encoding conversions included,
# but runs no smudge filter, so a file such as a Git LFS pointer is written as
# committed; and runs no hook. Fails when git reports an error or warning, which it
# does without failing when it cannot remove a file. Refuses a clone where the branch
# is a symbolic ref, or where another branch's name, or a directory of it, differs from
# the branch's, or a directory of it, only in letter case, or where git resolves the
# upstream to another ref; one that would write the seed's symbolic links as plain
# files; and a reused clone, whose files the image may have put in place through a
# smudge filter, where git has a smudge or process filter configured and any attributes
# file git could read mentions `filter`.
# $1 the branch, $2 the seed, $3 `reused` for a repository the clone did not make.
_CHECKOUT = r"""
set -u
branch=$1 seed=$2 reused=$3
if git symbolic-ref -q "refs/heads/$1" > /dev/null; then
  echo "refs/heads/$1 is a symbolic ref, which the git channel does not support"
  exit 3
fi
# on a file system that ignores case, such a name is the same file or directory; the
# Kelvin sign and the long s are the characters such a file system takes for ASCII ones
other=$(git for-each-ref --format='%(refname)' refs/heads/ | awk -v want="refs/heads/$1" \
  -v kelvin="$(printf '\342\204\252')" -v long_s="$(printf '\305\277')" '
  function fold(s) { gsub(kelvin, "k", s); gsub(long_s, "s", s); return tolower(s) }
  BEGIN { n = split(want, w, "/") }
  { m = split($0, r, "/")
    for (i = 1; i <= n && i <= m && fold(r[i]) == fold(w[i]); i++)
      if (r[i] != w[i]) { print; exit } }')
if [ -n "$other" ]; then
  echo "$other and refs/heads/$1 have a name or directory that differs only in letter case, which the git channel does not support"
  exit 3
fi
if [ "$(git config --type=bool core.symlinks 2> /dev/null)" = false ] \
  && git ls-tree -r "$seed" | cut -c1-6 | grep -qx 120000; then
  echo "has core.symlinks set to false, which would write the seed's symbolic links as plain files"
  exit 3
fi
# the image's checkout hooks and smudge filters do not run on the seed
set -- -c core.hooksPath=/dev/null
driver=$(git config --name-only --get-regexp '^filter\..*\.(smudge|process)$' | head -n 1)
if [ "$reused" = reused ] && [ -n "$driver" ]; then
  # every attributes file git could read, as text: the seed's, the working tree's, the
  # repository's own, the user's and the system's
  global=$(git config --path core.attributesFile) || global=${XDG_CONFIG_HOME:-${HOME:-/}/.config}/git/attributes
  system=$(git var GIT_ATTR_SYSTEM 2> /dev/null) || system=/etc/gitattributes
  info=$(git rev-parse --git-path info/attributes) || exit 1
  found=$(git grep -l -F filter "$seed" -- ':(glob)**/.gitattributes' | head -n 1)
  [ -n "$found" ] || found=$(find . -path ./.git -prune -o -name .gitattributes -type f -exec grep -l -F filter {} + | head -n 1)
  [ -n "$found" ] || found=$(grep -l -s -F filter "$info" "$global" "$system" | head -n 1)
  if [ -n "$found" ]; then
    echo "has a git filter configured ($driver) and attributes that mention filter ($found), so the git channel, which writes the seed's files as committed, could replace content its image put in place"
    exit 3
  fi
fi
# no recorded size, time or mode makes git keep a file as it is
git ls-files -s -z | git "$@" update-index -z --index-info || exit 1
filters=$(git config --name-only --get-regexp '^filter\..*\.(smudge|process)$' | sed 's/^filter\.\(.*\)\.[^.]*$/\1/' | sort -u)
export no_filter= filter_optional=false
while IFS= read -r f; do
  [ -z "$f" ] || set -- "$@" --config-env="filter.$f.smudge=no_filter" \
    --config-env="filter.$f.process=no_filter" --config-env="filter.$f.required=filter_optional"
done <<EOF
$filters
EOF
if ! errors=$(git "$@" checkout -q -f -B "$branch" "$seed" 2>&1 > /dev/null) \
  || printf '%s\n' "$errors" | grep -Eq '^(warning|error|fatal): '; then
  printf '%s\n' "$errors" >&2
  exit 1
fi
git config --replace-all "branch.$branch.remote" origin || exit 1
git config --replace-all "branch.$branch.merge" "refs/heads/$branch" || exit 1
upstream=$(git rev-parse -q --verify --symbolic-full-name "$branch@{upstream}") || upstream=
if [ "$upstream" != "refs/remotes/origin/$branch" ]; then
  echo "git resolves the branch's upstream to ${upstream:-no ref}, not refs/remotes/origin/$branch"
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
        result = await _start_call(
            _sh(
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
            ),
            f"{where} could not be made",
        )
    finally:
        if source and hub.base:
            await _remove(target.sandbox, target.user, name)
    if not result.success:
        raise RuntimeError(f"{where} {_message(result)}")
    reused = "reused" in _lines(result.stdout)
    try:
        await fetch(hub, target, tips)
    except ToolError as ex:
        raise RuntimeError(
            f"{where} could not receive the hub's commits: {ex.message}"
        ) from ex
    failure = f"{where} could not check out {hub.branch!r}"
    result = await _start_call(
        _sh(
            target.sandbox,
            _CHECKOUT,
            hub.branch,
            hub.seed,
            "reused" if reused else "",
            user=target.user,
            cwd=target.dir,
        ),
        failure,
    )
    if not result.success:
        raise RuntimeError(f"{failure}: {_message(result)}")


# Fetch

# Marks the fetch as the clone's latest, then reports what the clone holds of the hub:
# writes a new object, made from the fetch's number, to `refs/swarm/fetch-epoch` and
# prints it, so that the ref changes of every earlier fetch, which check for their own
# object, change nothing from now on. Moves the ref only forward: refuses when it holds
# the mark of a fetch with this number or a higher one, which has started since, so
# that a probe that runs late cannot take the mark from a later fetch. Then refuses
# when the clone lacks the base, and prints the commits among the hub's tips and the
# tips of the clone's own and `origin/*` branches that it holds.
# $1 the base (empty without one), $2 the fetch's number, then the hub's branch tips.
_FETCH_PROBE = r"""
set -u
base=$1 number=$2; shift 2
epoch=$(printf 'inspect-swarm fetch %s\n' "$number" | git hash-object -w --stdin) || exit 1
while :; do
  old=$(git rev-parse -q --verify refs/swarm/fetch-epoch) || old=
  if [ -n "$old" ]; then
    last=$(git cat-file blob "$old" 2> /dev/null | sed -n 's/^inspect-swarm fetch \([0-9][0-9]*\)$/\1/p')
    if [ -z "$last" ]; then
      echo "this clone's refs/swarm/fetch-epoch holds something other than a fetch's mark, so it cannot fetch"
      exit 3
    fi
    if [ "$last" -ge "$number" ]; then
      echo "a later fetch of this clone has started"
      exit 3
    fi
  fi
  # only from the mark just read; another fetch's mark in between is read again
  err=$(git -c core.hooksPath=/dev/null update-ref --no-deref refs/swarm/fetch-epoch "$epoch" "$old" 2>&1) && break
  [ "$(git rev-parse -q --verify refs/swarm/fetch-epoch)" != "$old" ] || { printf '%s\n' "$err" >&2; exit 1; }
done
echo "epoch $epoch"
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
{ printf '%s\n' "$@"; git for-each-ref --format='%(objectname)' refs/heads/ refs/remotes/origin/; } \
  | git cat-file --batch-check='%(objectname) %(objecttype)' | sed -n 's/^\(.*\) commit$/have \1/p' | sort -u
"""

# Refuses when the base's objects or the history after it are incomplete (a shallow
# boundary after the base included), then makes the clone's `origin/*` exactly the refs
# given on stdin as `update` lines of update-ref input, running no hook: deletes every
# other `origin/*` ref, dangling ones included, and writes every ref itself, never one a
# symbolic ref points to. Deletions and updates are one transaction, which starts with
# stdin's `verify` line for the fetch's epoch, so that once a later fetch has marked
# itself, this one changes nothing. Refuses, changing nothing, when a ref to delete and
# one to write are a name and a name below it, which git cannot swap in one
# transaction, and when the clone has refs of a remote whose name differs from
# `origin` only in letter case, which a file system that ignores case keeps in the same
# directory as origin's.
# $1 the base (empty without one), then the hub's tips.
_FETCH_APPLY = r"""
set -u
base=$1; shift
input=$(cat)
fence=$(printf '%s\n' "$input" | grep '^verify refs/swarm/fetch-epoch ')
updates=$(printf '%s\n' "$input" | grep '^update ')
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
alias=$(GIT_REF_PARANOIA=1 git for-each-ref --format='%(refname)' refs/remotes/ \
  | awk -F/ 'tolower($3) == "origin" && $3 != "origin" { print; exit }') || exit 1
if [ -n "$alias" ]; then
  echo "this clone has $alias, of a remote whose name differs from origin only in letter case, which the git channel does not support"
  exit 3
fi
wanted=$(printf '%s\n' "$updates" | sed -n 's/^update \([^ ]*\) .*/\1/p')
loose=$(git rev-parse --git-path refs/remotes/origin) || exit 1
refs=$(GIT_REF_PARANOIA=1 git for-each-ref --format='%(refname)' refs/remotes/origin/) || exit 1
files=
if [ -d "$loose" ]; then files=$(cd "$loose" && find . ! -type d) || exit 1; fi
stale=$({
  printf '%s\n' "$refs"
  printf '%s\n' "$files" | while IFS= read -r f; do
    [ -n "$f" ] || continue
    name=refs/remotes/origin/${f#./}
    if git check-ref-format "$name"; then printf '%s\n' "$name"; fi
  done
} | sed '/^$/d' | sort -u | grep -vxF -f /dev/fd/3 3<<WANTED
${wanted:-//}
WANTED
)
conflict=$({ printf '%s\n' "$wanted" | sed 's/^/w /'; printf '%s\n' "$stale" | sed '/^$/d; s/^/d /'; } | awk '
  { name = substr($0, 3) }
  /^w / { want[name] = 1; next }
  { for (w in want) if (index(w, name "/") == 1 || index(name, w "/") == 1) { print name " " w; exit } }')
if [ -n "$conflict" ]; then
  echo "this clone's ${conflict%% *}, which the shared repository does not have, is in the way of ${conflict#* }, and git cannot replace one with the other in one step; delete ${conflict%% *} to fetch"
  exit 3
fi
{
  printf '%s\n' "$fence"
  printf '%s\n' "$stale" | sed '/^$/d; s/^/delete /'
  printf '%s\n' "$updates"
} | git -c core.hooksPath=/dev/null update-ref --no-deref --stdin || exit 1
"""


_last_fetch = 0


# A number for a fetch, higher than every earlier fetch's in this process, and, from
# the clock, than those of earlier processes.
def _fetch_number() -> int:
    global _last_fetch
    _last_fetch = max(time.time_ns(), _last_fetch + 1)
    return _last_fetch


# Brings every hub branch into the clone as `origin/<branch>`, with the objects it
# lacks, and removes every other `origin/*` ref. The transfer leaves out what the hub's
# tips and the clone's branch tips that both hold reach. Raises ToolError when the
# clone lacks the base, its objects or the history after it, or the transfer fails,
# and ValueError given no branches.
async def fetch(hub: Hub, target: GitTarget, tips: Mapping[str, str]) -> None:
    if not tips:
        raise ValueError("git channel: a fetch needs the hub's branches; it got none.")
    # the branches as they are now, for the whole fetch
    tips = dict(tips)
    wants = sorted(set(tips.values()))
    probe = await _tool_sh(
        target,
        _FETCH_PROBE,
        hub.base or "",
        str(_fetch_number()),
        *wants,
        action="fetch",
    )
    pairs = _pairs(probe.stdout)
    epoch = _fields(probe.stdout).get("epoch", "")
    if not _SHA1.fullmatch(epoch):
        raise _unreadable("fetch")
    held = {rest for kind, rest in pairs if kind == "have" and _SHA1.fullmatch(rest)}
    try:
        haves = await _commits_in(
            hub.git_dir, held | ({hub.base} if hub.base else set())
        )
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
    except (_GitError, TimeoutError, OSError) as ex:
        raise ToolError(f"git_fetch failed: {ex}") from ex
    if _pack_count(pack):
        await _tool_sh(
            target,
            "git index-pack --stdin --fix-thin > /dev/null",
            input=pack,
            action="fetch",
        )
    await _tool_sh(
        target,
        _FETCH_APPLY,
        hub.base or "",
        *wants,
        input="".join(
            [
                f"verify refs/swarm/fetch-epoch {epoch}\n",
                *(
                    f"update refs/remotes/origin/{branch} {tip}\n"
                    for branch, tip in tips.items()
                ),
            ]
        ),
        action="fetch",
    )


# Push

# Reports what a push of the clone's branch would transfer: refuses when the clone lacks
# the base or has no such branch, then prints the branch, its tip, which of the given hub
# commits the clone has, the number of commits the hub lacks and the commits they build
# on (the boundary), and the tips of the clone's own and `origin/*` branches, which the
# hub may hold too.
# $1 the base (empty without one), $2 the branch (empty for the checked-out one), then
# the hub commits to measure against.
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
git for-each-ref --format='common %(objectname)' refs/heads/ refs/remotes/origin/ || exit 1
"""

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
# without bitmaps, which would leave out every object the base reaches, history
# before it included, which the shared repository does not hold
{ echo "$tip"; sed 's/^/^/'; } | git -c pack.useBitmaps=false pack-objects -q --revs --stdout > "$tmp/push.pack" || exit 1
echo "size $(($(wc -c < "$tmp/push.pack")))"
"""
)


# Brings a member's branch (None for the one checked out in its clone) into the hub's
# object store and checks it, without moving any branch. What the push transfers stays
# in a quarantine object directory until every check has passed; then the history the
# checks covered, and nothing else the transfer held, enters the store, unless the push
# cannot fast-forward the branch. The caller commits the push: it moves the branch to
# the check's `new` only if the branch is still at `old` and the name still coexists
# with every hub branch. With a base, every commit the push brings must build on it: a
# history with a new root commit, which history from before the base also has, is
# refused. Raises ToolError naming the check the push failed, or the transfer's failure.
async def receive_push(
    hub: Hub, target: GitTarget, branch: str | None, tips: Mapping[str, str]
) -> PushCheck:
    # the branches as they are now, for the whole push
    tips = dict(tips)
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
                quarantine = await _quarantine(hub.root, pack)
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
        if hub.base is not None:
            root = await _host_git(
                hub.git_dir,
                "rev-list",
                "--max-parents=0",
                "--max-count=1",
                tip,
                "--not",
                *known,
                env=env,
            )
            if root.strip():
                raise ToolError(
                    f"git_push was refused: the branch's history reaches a root commit, {root.decode().strip()}, and every commit must build on the shared repository's base {hub.base}. "
                    f"Rebase the work onto origin/{hub.branch} and push again."
                )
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
# the paths that differ between them. Each file it writes holds its committed bytes:
# the git directory's `info/attributes`, which outranks any `.gitattributes` file,
# turns every line-ending, encoding and ident conversion off. A result file where
# `path` has a directory replaces the directory, with whatever it holds. Fails when git
# fails, and when an entry the result deletes is still there or cannot be inspected
# (git does not fail when it cannot remove a file); a directory is left there only
# where the result has one. Every file and directory it creates is created without
# group or other write permission. The pack of the trees' objects comes on stdin.
# $1 the temporary directory's name, $2 path, $3 the seed's tree, $4 the result's tree,
# $5 1 when `path`'s repository holds the base, whose objects the git directory borrows.
_FINAL = (
    _SCRATCH_ROOT
    + r"""
set -u
umask 022
path=$2 seed=$3 result=$4
root=$(scratch_root "$path") || { echo "no temporary directory: $root"; exit 1; }
tmp=$root/$1
mkdir -m 700 "$tmp" || exit 1
for v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export LC_ALL=C GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 \
  HOME="$tmp" XDG_CONFIG_HOME="$tmp/xdg" GIT_DIR="$tmp/git" GIT_INDEX_FILE="$tmp/index" \
  RESULT="$result"
git init -q --bare --template= --object-format=sha1 "$GIT_DIR" || exit 1
git config core.bare false || exit 1
mkdir -p "$GIT_DIR/info" || exit 1
# every file as committed: no line-ending, encoding or ident conversion
echo '* -text -eol -crlf -ident -working-tree-encoding' > "$GIT_DIR/info/attributes" || exit 1
if [ "$5" = 1 ]; then
  (cd "$path/.git/objects" && pwd -P) > "$GIT_DIR/objects/info/alternates" || exit 1
fi
git index-pack --stdin --fix-thin > /dev/null || exit 1
mkdir -p "$path" || exit 1
git read-tree "$seed" || exit 1
git --work-tree="$path" read-tree --reset -u "$seed" "$result" || exit 1
git diff-tree -r -z --name-only --no-renames --diff-filter=D "$seed" "$result" > "$tmp/deleted" || exit 1
cd "$path" || exit 1
xargs -0 sh -c "$GONE" sh < "$tmp/deleted" || exit 1
"""
)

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
    deadline = anyio.current_time() + timeout
    with anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(timeout):
                await _final_write(hub, result, name)
            # a provider can finish a command it was asked to cancel and report success
            if anyio.current_time() >= deadline:
                raise TimeoutError()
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
                    default=True,
                )


async def _final_write(hub: Hub, result: str, name: str) -> None:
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
    written = await _default_sh(
        hub.sandbox,
        _FINAL,
        name,
        _shell_path(hub.path),
        seed_tree,
        result_tree,
        "1" if hub.base else "0",
        env={"GONE": _GONE},
        input=pack,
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
    input: str | bytes | None = None,
    timeout: int = _SANDBOX_TIMEOUT,
) -> ExecResult[str]:
    return await sandbox.exec(
        ["sh", "-c", _PROLOGUE + script, "sh", *args],
        input=input,
        user=user,
        cwd=cwd,
        timeout=timeout,
    )


# a script run in the task's default sandbox as its default user, whatever identity
# the caller runs under, with git and every other command found in the system
# directories alone
async def _default_sh(
    sandbox: SandboxEnvironment,
    script: str,
    *args: str,
    env: dict[str, str] | None = None,
    input: str | bytes | None = None,
    timeout: int = _SANDBOX_TIMEOUT,
) -> ExecResult[str]:
    return await privileged_shell(
        sandbox,
        _PROLOGUE + script,
        *args,
        user=None,
        input=input,
        env=env,
        timeout=timeout,
    )


# a script run in a member's clone during its tool call, any failure a ToolError
async def _tool_sh(
    target: GitTarget,
    script: str,
    *args: str,
    action: str,
    input: str | bytes | None = None,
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
# was cancelled before it returned is removed too. A command that the provider leaves
# running after its call returns can still make its directory after that removal, and
# then leaves it behind.
def _scratch_name() -> str:
    return f"inspect-swarm-{uuid.uuid4().hex}"


# removes the temporary directory `name`, made outside the directory `outside` if
# given and from the working directory `cwd`, in the task's default sandbox as its
# default user when `default`, best effort, within `within` seconds whatever cancels
# the caller
async def _remove(
    sandbox: SandboxEnvironment,
    user: str | None,
    name: str,
    within: float = _CLEANUP_TIMEOUT,
    outside: str = "",
    cwd: str | None = None,
    default: bool = False,
) -> None:
    script = _SCRATCH_ROOT + 'r=$(scratch_root "$2") && rm -rf -- "${r:?}/${1:?}"'
    timeout = max(1, math.ceil(within))
    with anyio.move_on_after(within, shield=True):
        try:
            if default:
                await _default_sh(sandbox, script, name, outside, timeout=timeout)
            else:
                await _sh(
                    sandbox,
                    script,
                    name,
                    outside,
                    user=user,
                    cwd=cwd,
                    timeout=timeout,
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
# The input is read from a temporary file, so that git can stop reading it, as it does
# when it rejects a pack, and still report why; the file is written in a worker thread
# within the same deadline, so that a slow disk blocks neither other samples nor it.
async def _host_git(
    git_dir: Path | None,
    *args: str,
    input: bytes | None = None,
    env: Mapping[str, str] | None = None,
    bounded: bool = True,
) -> bytes:
    cmd = ["git", *(["--git-dir", str(git_dir)] if git_dir else []), *args]
    with anyio.fail_after(_HOST_TIMEOUT if bounded else None):
        stdin = await anyio.to_thread.run_sync(
            _input_file, input or b"", abandon_on_cancel=True
        )
        with stdin:
            result = await anyio.run_process(
                cmd, stdin=stdin, check=False, env=_host_env(env)
            )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise _GitError(
            f"git {args[0]}: {message[:2000] or f'exit status {result.returncode}'}"
        )
    return result.stdout


# a temporary file holding `data`, read from its start
def _input_file(data: bytes) -> IO[bytes]:
    file = tempfile.TemporaryFile()
    try:
        file.write(data)
        file.seek(0)
    except BaseException:
        file.close()
        raise
    return file


# pack-objects input: the commits wanted, then those the receiver has
def _revs(wanted: Iterable[str], have: Iterable[str]) -> bytes:
    return "".join([*(f"{c}\n" for c in wanted), *(f"^{c}\n" for c in have)]).encode()


# the number of objects in a pack, from its header
def _pack_count(pack: bytes) -> int:
    return int.from_bytes(pack[8:12], "big") if len(pack) >= 12 else 0


# Indexes a pushed pack into a new quarantine object directory beside the hub's store,
# which borrows the store's objects, with git's strict object checks (which also refuse
# a pack naming an object neither holds). Returns the directory, or None for a pack of
# no objects. Git commands see the quarantined objects with `_objects_env()`;
# `_promote()` moves the checked ones into the store.
async def _quarantine(root: Path, pack: bytes) -> Path | None:
    if _pack_count(pack) == 0:
        return None
    quarantine = root / "incoming" / uuid.uuid4().hex
    try:
        (quarantine / "pack").mkdir(parents=True)
        (quarantine / "info").mkdir()
        objects = root / "hub.git" / "objects"
        (quarantine / "info" / "alternates").write_text(f"{objects}\n")
        await _host_git(
            root / "hub.git",
            "index-pack",
            "--stdin",
            "--strict",
            input=pack,
            env=_objects_env(quarantine),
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


# The path of the first gitlink a commit reachable from `tip` and not from `known` adds,
# against any of its parents, or None. Commits reachable from `known` were checked when
# they entered.
async def _gitlink(
    git_dir: Path,
    tip: str,
    known: Iterable[str],
    env: Mapping[str, str] | None = None,
) -> str | None:
    listed = await _host_git(
        git_dir,
        "log",
        "--raw",
        "-z",
        "-m",
        "--root",
        "--no-renames",
        "--diff-filter=AT",
        "--format=",
        tip,
        "--not",
        *sorted(set(known)),
        env=env,
    )
    # each entry is `:<old mode> <new mode> <old id> <new id> <status>`, then its path
    fields = listed.split(b"\0")
    for entry, path in zip(fields[0::2], fields[1::2], strict=False):
        if entry.split(b" ")[1:2] == [b"160000"]:
            return path.decode(errors="replace")
    return None
