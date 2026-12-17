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
from dataclasses import dataclass, replace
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
# task's directory there, which seeded it and whose repository holds the base's history,
# with that directory's physical path as seeding found it (None when it did not exist).
@dataclass
class Hub:
    root: Path
    branch: str
    base: str | None
    seed: str
    sandbox: SandboxEnvironment
    path: str
    task_dir: str | None = None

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
    version = await _start_call(
        _host_git(None, "--version"),
        "git channel: could not run git on the swarm's host",
    )
    _check_version(version.decode(), "on the swarm's host")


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
    script = f"command -v git >/dev/null 2>&1 || {{ echo {_NO_GIT}; exit 3; }}; git --version"
    failure = f"git channel: could not run git in sandbox {name!r}"
    result = await _start_call(
        # from /, since the sandbox's working directory may be one the user cannot enter
        _default_sh(sandbox, script)
        if default
        else _sh(sandbox, script, user=user, cwd="/"),
        failure,
    )
    if result.returncode == _REFUSED and _lines(result.stdout) == [_NO_GIT]:
        where = f" in the system directories ({SYSTEM_PATH})" if default else ""
        raise RuntimeError(
            f"git channel: git is not installed in sandbox {name!r}{where}."
        )
    if not result.success:
        raise RuntimeError(f"{failure}: {_message(result)}")
    _check_version(result.stdout, f"in sandbox {name!r}")


# what the sandbox check prints when it finds no git, which git itself never prints
_NO_GIT = "inspect-swarm-no-git"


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
    printf '%s\n' "$r"; return 0
  done
  printf '%s\n' "${why#; }"
  return 1
}
"""

# A shell function for the seed's script: succeeds when the directory $1 has a .git
# whose verdict git cannot give, because it is not a directory or this user cannot
# read it, or the HEAD, objects or refs git looks for in it.
_UNREADABLE_GIT = r"""
unreadable_git() {
  g=$1/.git
  { [ -e "$g" ] || [ -L "$g" ]; } || return 1
  { [ -d "$g" ] && [ ! -L "$g" ] && [ -r "$g" ] && [ -x "$g" ]; } || return 0
  for f in HEAD objects refs; do
    if { [ -e "$g/$f" ] || [ -L "$g/$f" ]; } \
      && ! { [ -r "$g/$f" ] && { [ -f "$g/$f" ] || [ -x "$g/$f" ]; }; }; then
      return 0
    fi
  done
  return 1
}
"""

# A shell function: succeeds when the repository is a partial clone, whose git can
# fetch missing objects from another repository: it names a promisor remote, or has a
# remote git takes for one (`promisor` true, or any `partialCloneFilter`). A `promisor`
# setting that is not a boolean counts too.
_PARTIAL_CLONE = r"""
partial_clone() {
  git config --get-all extensions.partialClone > /dev/null && return 0
  git config --name-only --get-regexp '^remote\..*\.partialclonefilter$' > /dev/null && return 0
  promisors=$(git config --type=bool --get-regexp '^remote\..*\.promisor$')
  case $? in 0) ;; 1) return 1 ;; *) return 0 ;; esac
  enabled=$(printf '%s\n' "$promisors" | grep -c ' true$')
  [ $? -le 1 ] || return 0
  [ "$enabled" != 0 ]
}
"""

# A shell function for the seed's script, run in the task repository's working tree:
# prints the first git setting in effect there that the channel does not support, or
# nothing. The channel stages as a plain repository does, so a task repository that
# changes how git stages or reads its objects is refused at the start rather than
# reproduced.
_UNSUPPORTED = (
    _PARTIAL_CLONE
    + r"""
unsupported() {
  git rev-parse --absolute-git-dir > /dev/null || { echo "a git directory git cannot read"; return 0; }
  if [ "$(git config --type=bool core.sparseCheckout)" = true ] || [ "$(git config --type=bool index.sparse)" = true ]; then
    echo "a sparse checkout or sparse index (core.sparseCheckout or index.sparse)"
  elif git config --get-all core.worktree > /dev/null; then
    echo "a working tree elsewhere (core.worktree)"
  elif partial_clone; then
    echo "a partial clone (extensions.partialClone, remote.<name>.promisor or remote.<name>.partialCloneFilter)"
  elif [ -n "$(git for-each-ref --count=1 --format='%(refname)' refs/replace/)" ]; then
    echo "replacement objects (refs/replace/)"
  elif [ "$(git config --type=bool extensions.worktreeConfig)" = true ]; then
    echo "worktree-scoped configuration (extensions.worktreeConfig)"
  elif git config --name-only --get-regexp '^includeif\.' > /dev/null; then
    echo "conditional includes (includeIf)"
  elif git config --get-all core.fsmonitor > /dev/null; then
    echo "a file system monitor (core.fsmonitor)"
  # the index is read only once no file system monitor can run; with core.splitIndex
  # true git names the shared index an index split on disk uses, and one of zeros for
  # an index it would split only on its next write
  elif [ "$(git config --type=bool core.splitIndex)" = true ] \
    || case $(git -c core.splitIndex=true rev-parse --shared-index-path) in
      "" | *sharedindex.0000000000000000000000000000000000000000) false ;;
    esac; then
    echo "a split index (core.splitIndex, or an index split with update-index --split-index)"
  elif git ls-files -t | grep -q '^S '; then
    echo "skip-worktree entries in the index (update-index --skip-worktree)"
  fi
}
"""
)

# The start of every script the channel runs in a sandbox: clears the git environment
# variables that choose a repository, its objects, its index or the file git config
# writes; turns off every source of git settings, ignore rules and attributes from
# outside the repository (the account's and the system's files, those under
# XDG_CONFIG_HOME, which point below /dev/null where nothing can be, and settings given
# through the environment), so that the channel's git reads only the repository's own;
# reads history without replacement objects or grafts (whose file points below
# /dev/null too); turns off git's tracing, which writes to standard error or a file;
# and fixes the locale, so that git's
# messages, which some scripts read, and letter case are the same in every sandbox.
_PROLOGUE = r"""
unset GIT_DIR GIT_WORK_TREE GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_NAMESPACE GIT_SHALLOW_FILE \
  GIT_REPLACE_REF_BASE GIT_QUARANTINE_PATH GIT_PREFIX \
  GIT_CEILING_DIRECTORIES GIT_DISCOVERY_ACROSS_FILESYSTEM GIT_CONFIG \
  GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_ATTR_SOURCE
for v in $(env | sed -n 's/^\(GIT_TRACE[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 \
  XDG_CONFIG_HOME=/dev/null GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null/grafts \
  LC_ALL=C
export GIT_CONFIG_NOSYSTEM GIT_CONFIG_GLOBAL GIT_ATTR_NOSYSTEM XDG_CONFIG_HOME \
  GIT_NO_REPLACE_OBJECTS GIT_GRAFT_FILE LC_ALL
"""

# Seeding

# Reads `path` and makes the seed, as the sandbox's default user, writing nothing in
# `path`: refuses a `path` inside a repository's own files, or one that is absent or not
# a repository's top level and lies inside a repository, and a repository at `path` that
# user does not own, with its directory; with a commit checked out in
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
    + _UNREADABLE_GIT
    + r"""
set -u
path=$1
refuse() { printf '%s\n' "$1"; exit 3; }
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
# across file systems, so that a mount inside a repository counts as inside it
export GIT_DISCOVERY_ACROSS_FILESYSTEM=1
if [ "$(git -C "$probe" rev-parse --is-inside-git-dir 2>/dev/null)" = true ]; then
  refuse "lies inside a git repository's own files"
fi
# git stops at the nearest repository, which can itself lie inside another's own
# files, so each directory above is asked whether it is a git directory
d=$(cd "$probe" && pwd -P && echo x) || exit 1
d=${d%?x}
while [ "$d" != / ]; do
  d=$(dirname -- "$d")
  if git --git-dir="$d" rev-parse --git-dir > /dev/null 2>&1; then
    refuse "lies inside a git repository's own files, at $d"
  fi
  # git takes a git directory it cannot inspect, such as one whose HEAD this user
  # cannot read, for none
  if [ -d "$d/objects" ] && [ -d "$d/refs" ] && { [ -e "$d/HEAD" ] || [ -L "$d/HEAD" ]; }; then
    refuse "lies inside $d, which has a git repository's own files that git cannot inspect, so the git channel cannot tell whether it lies inside them"
  fi
done
repo=0
if [ "$probe" = "$path" ] && { [ -e "$path/.git" ] || [ -L "$path/.git" ]; }; then
  { [ -d "$path/.git" ] && [ ! -L "$path/.git" ]; } || refuse "has a .git that is not a directory"
  # git reads only a repository its user owns
  { [ -O "$path" ] && [ -O "$path/.git" ]; } \
    || refuse "holds a git repository that the sandbox's default user (uid $(id -u)) does not own, and the git channel reads it as that user; give the repository and its directory to that user, or make their owner the sandbox's default user"
  repo=1
elif top=$(git -C "$probe" rev-parse --show-toplevel 2>&1); then
  refuse "lies inside the git repository at $top but is not its top level"
else
  # only git's word that no repository holds it makes it a plain directory
  case $top in
    "fatal: not a git repository"*)
      # git passes over a .git it cannot read, so one above that this user cannot
      # read is a repository git could not inspect
      d=$(cd "$probe" && pwd -P) || exit 1
      while :; do
        if unreadable_git "$d"; then
          refuse "lies below $d, whose .git git cannot read, so the git channel cannot tell whether that repository holds it"
        fi
        [ "$d" != / ] || break
        d=$(dirname -- "$d")
      done ;;
    *) printf '%s\n' "could not tell whether it lies inside a git repository: $top" >&2; exit 1 ;;
  esac
fi
# the physical path of what exists, trailing line breaks included
real=$(cd "$probe" && pwd -P && echo x) || exit 1
real=${real%?x}
case $real in *"
"*) refuse "$line_break" ;; esac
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
  # git takes a missing index for an empty one; one that is there but is not a file,
  # which some probes below would pass over, is refused
  if [ ! -f .git/index ] && { [ -e .git/index ] || [ -L .git/index ]; }; then
    refuse "holds a repository whose index (.git/index) is not a file git can read"
  fi
  setting=$(unsupported)
  [ -z "$setting" ] || refuse "holds a repository that uses $setting, which the git channel does not support"
  # the checkout's own ref, by its full name, or its detached commit, and never another
  # ref git's revision rules would take for HEAD when the branch does not exist
  no_commit="holds a repository whose HEAD names no commit git can read"
  base=
  head=$(git --git-dir=.git symbolic-ref -q HEAD 2> /dev/null)
  case $? in
    0)
      git --git-dir=.git show-ref --verify -q "$head" 2> /dev/null
      case $? in
        0) base=$(git --git-dir=.git rev-parse -q --verify "$head^{commit}") || refuse "$no_commit" ;;
        # an unborn branch, a local one that does not exist yet, has no commit
        1) case $head in refs/heads/?*) ;; *) refuse "$no_commit" ;; esac ;;
        *) refuse "$no_commit" ;;
      esac ;;
    # only a detached HEAD, which names its commit
    1) base=$(git --git-dir=.git rev-parse -q --verify 'HEAD^{commit}') || refuse "$no_commit" ;;
    *) refuse "$no_commit" ;;
  esac
fi
tmp=$root/$3
mkdir -m 700 "$tmp" || exit 1
printf '%s\n' "tmp $tmp"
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
# Git config exits 1 when nothing matches; any other failure stops the staging, so
# that no lookup that failed leaves a driver on.
names=$(git config --name-only --get-regexp '^filter\..*\.(clean|process)$')
[ $? -le 1 ] || exit 1
filters=$(printf '%s\n' "$names" | sed 's/^filter\.\(.*\)\.[^.]*$/\1/') || exit 1
export no_filter= filter_required=true
while IFS= read -r f; do
  [ -n "$f" ] || continue
  clean=$(git config --get "filter.$f.clean")
  [ $? -le 1 ] || exit 1
  process=$(git config --get "filter.$f.process")
  [ $? -le 1 ] || exit 1
  # git runs no driver whose commands are empty
  [ -n "$clean$process" ] || continue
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
printf '%s\n' "dir $here"
echo "base $base"
echo "seed $seed"
size=$(wc -c < "$tmp/seed.pack") || exit 1
echo "size $((size))"
"""
)

_SEED_MESSAGE = "Seed the swarm's shared repository from the task's working tree"


# Creates the hub and seeds it from `path` in the sample's default sandbox, as its
# default user. Raises RuntimeError, naming the path and the reason, when `path` cannot
# seed it or git on the host fails.
async def seed_hub(sandbox: SandboxEnvironment, path: str, branch: str) -> Hub:
    where = f"git channel: {path!r} in the default sandbox"
    task = _check_local_path(sandbox, path, where)
    try:
        if task is not None:
            # in the local sandbox the hub's files must not be among those it seeds
            # from, checked before the hub's directory is made, which would change the
            # task's
            temp = os.path.realpath(tempfile.gettempdir())
            if temp == task or _inside(temp, task):
                raise RuntimeError(
                    f"{where}: the host's temporary directory {temp!r} lies inside it; set TMPDIR to a directory outside it."
                )
        root = Path(tempfile.mkdtemp(prefix="inspect-swarm-hub-"))
    except OSError as ex:
        raise RuntimeError(
            f"{where}: the host could not make a directory for the hub: {type(ex).__name__}: {ex}"
        ) from ex
    try:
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
        # on every file system, since a clone or the final write may be on one that
        # takes the two names for one entry
        names = await _host_git(
            hub_dir, "ls-tree", "-r", "-t", "-z", "--name-only", seed, bounded=False
        )
        twins = _folding_twins(names)
        if twins is not None:
            raise RuntimeError(
                f"{where} has {twins[0]!r} and {twins[1]!r}, which match under Unicode case folding or normalization and are one entry on a file system that ignores letter case, and the git channel does not support that."
            )
        return Hub(root, branch, base, seed, sandbox, path, fields.get("dir"))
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


# In the local sandbox, `path` resolved, symbolic links included, against the sample's
# directory, which it must lie inside; None in any other sandbox.
def _check_local_path(sandbox: SandboxEnvironment, path: str, where: str) -> str | None:
    if not _is_local(sandbox):
        return None
    root = os.path.realpath(sandbox.as_type(LocalSandboxEnvironment).directory.name)
    resolved = os.path.realpath(os.path.join(root, path))
    if posixpath.isabs(path) or not (resolved == root or _inside(resolved, root)):
        raise RuntimeError(
            f"{where}: in the local sandbox the path must be relative and resolve, symbolic links included, inside the sample's directory."
        )
    return resolved


# The target with the directory its commands run in: in the local sandbox, the
# clone's directory checked again and resolved to an absolute path, so that neither a
# directory moved since nor a sandbox identity's working directory changes where git
# runs.
def _bound(target: GitTarget, where: str) -> GitTarget:
    resolved = _check_local_path(target.sandbox, target.dir, where)
    return target if resolved is None else replace(target, dir=resolved)


# the clone, bound for a member's tool call, any refusal a ToolError
def _tool_target(target: GitTarget, action: str) -> GitTarget:
    try:
        return _bound(target, f"git_{action} failed: the clone {target.dir!r}")
    except RuntimeError as ex:
        raise ToolError(str(ex)) from ex


# Clones

# Makes a member's clone, as the member: a new repository at the clone's directory,
# whose configuration the channel writes alone. Refuses first, changing nothing, a
# member name git would change, environment that gives commits another identity, and a
# directory that exists but that this user cannot list or does not own. In a shared sandbox (a source
# given) the directory must be absent or empty, and neither the task's directory nor
# inside it, and with a base the repository reads
# the objects of `path`'s repository, and its shallow boundary; a source without the
# base is refused, and the git directory made for it removed, with the clone's
# directory when this call made it (not the directories above it git made). In a member's own sandbox
# a task with a base is refused, since its clone could not hold the base, and so is a
# git repository at the directory, which the channel does not yet support there; the
# directory may hold the image's files. Then, in either layout, refuses with $7 when it
# is not empty. Then sets the member's identity as author and
# committer, `origin`'s URL, which does not exist, the standard mapping of its branches
# to `origin/*`, and the repository's own hooks directory.
# $1 the clone's directory, $2 the source (empty in a member's own sandbox), $3 the base
# (empty without one), $4 the member's name, $5 its email, $6 origin's URL, $7 why the
# clone cannot take the seed (empty when it can), $8 1 when the seed
# has symbolic links (empty otherwise).
_CLONE = r"""
set -u
dir=$1 source=$2 base=$3
refuse() { printf '%s\n' "$1"; exit 3; }
# git drops some characters from a name, so the member's must be one it keeps
case $(cd / && GIT_AUTHOR_NAME=$4 GIT_AUTHOR_EMAIL=$5 git var GIT_AUTHOR_IDENT 2> /dev/null) in
  "$4 <$5> "*) ;;
  *) refuse "cannot give commits the member's name $4 as it is: git drops < and > from a name, and some punctuation and spaces from its ends" ;;
esac
for who in AUTHOR COMMITTER; do
  case $(cd / && git -c user.name="$4" -c user.email="$5" var "GIT_${who}_IDENT" 2> /dev/null) in
    "$4 <$5> "*) ;;
    *) refuse "has git environment that gives commits another $(echo "$who" | tr A-Z a-z) than the member (GIT_${who}_NAME or GIT_${who}_EMAIL)" ;;
  esac
done
existed=
if [ -e "$dir" ] || [ -L "$dir" ]; then
  existed=1
  # x ends the listing, so that an entry whose name is a line break still shows
  entries=$(ls -A -- "$dir" 2> /dev/null && echo x) || refuse "already exists, and this user cannot list what it holds"
  # git uses no repository whose directory another user owns
  [ -O "$dir" ] || refuse "already exists and belongs to another user, and git does not use a repository there"
fi
# a path as it resolves, the part of it that does not exist yet included
physical() {
  p=$1 rest=
  while [ ! -e "$p" ] && [ ! -L "$p" ]; do
    rest=/$(basename -- "$p")$rest
    p=$(dirname -- "$p")
  done
  p=$(cd "$p" && pwd -P && echo x) || return 1
  p=${p%?x}
  printf '%s\n' "${p%/}$rest"
}
objects= shallow=
if [ -n "$source" ]; then
  [ -z "$existed" ] || [ "$entries" = x ] || refuse "already exists and is not an empty directory"
  # the scorer reads the task's directory, which must not hold a clone
  at=$(physical "$dir") && task=$(physical "$source") || exit 1
  case $at/ in
    "$task"/*) refuse "is the task's directory ($task) or lies inside it, which must hold the task's files alone; give the clone a directory outside it" ;;
  esac
  if [ -n "$base" ]; then
    src=$(cd "$source" && pwd -P) || exit 1
    objects=$(cd "$src/.git/objects" && pwd -P) || exit 1
    shallow=$src/.git/shallow
  fi
elif [ -n "$base" ]; then
  refuse "is in a member's own sandbox, which the git channel does not yet support for a task with a base ($base); give the member a shared sandbox"
elif [ -e "$dir/.git" ] || [ -L "$dir/.git" ]; then
  refuse "already has a .git, and the git channel does not yet support a git repository in a member's own sandbox; remove it from the image or give the member a shared sandbox"
fi
[ -z "$7" ] || refuse "$7"
git init -q --template= --object-format=sha1 "$dir" || exit 1
# refuses, removing the git directory made here, and the clone's directory when this
# call made it; directories git init made above it stay
abandon() {
  rm -rf -- "${dir:?}/.git" || exit 1
  [ -n "$existed" ] || rmdir -- "$dir" || exit 1
  refuse "$1"
}
# git turns symbolic links off where the file system cannot make them, and would then
# write each as a file holding its target
if [ -n "$8" ]; then
  links=$(git --git-dir="$dir/.git" config --type=bool core.symlinks)
  [ $? -le 1 ] || exit 1
  [ "$links" != false ] \
    || abandon "cannot hold symbolic links, which the seed has, so its checkout would write them as plain files"
fi
if [ -n "$objects" ]; then
  printf '%s\n' "$objects" > "$dir/.git/objects/info/alternates" || exit 1
  if [ -f "$shallow" ]; then cp "$shallow" "$dir/.git/shallow" || exit 1; fi
  git --git-dir="$dir/.git" cat-file -e "$base^{commit}" 2> /dev/null \
    || abandon "has a git repository that lacks the base commit $base"
fi
# from here on, paths are the clone's own
cd "$dir" || exit 1
for who in user author committer; do
  git config "$who.name" "$4" || exit 1
  git config "$who.email" "$5" || exit 1
done
git config remote.origin.url "$6" || exit 1
git config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*' || exit 1
here=$(pwd -P && echo x) || exit 1
git config core.hooksPath "${here%?x}/.git/hooks" || exit 1
"""

# Checks the clone's `branch` out at the seed, with `refs/remotes/origin/<branch>` as
# its upstream: writes every file the seed tracks, with its executable bit, over any
# file already there. The clone's configuration names no
# filter, so a file such as a Git LFS pointer is written as committed. Fails when the
# quiet checkout prints anything, as git does without failing when it cannot remove a
# file, or when a committed `.gitattributes` file has a pattern or attribute name git
# ignores, which the task must fix.
# $1 the branch, $2 the seed.
_CHECKOUT = r"""
set -u
branch=$1 seed=$2
if ! errors=$(git checkout -q -f -B "$branch" "$seed" 2>&1 > /dev/null) || [ -n "$errors" ]; then
  printf '%s\n' "$errors" >&2
  exit 1
fi
git config branch."$branch".remote origin || exit 1
git config branch."$branch".merge "refs/heads/$branch" || exit 1
"""


# Makes a member's clone and brings it to the hub's branches (`tips`), with the hub's
# branch checked out at the seed. `source` is `path` in a shared sandbox, whose
# repository's objects the clone reads where seeding found it, or None in the member's
# own sandbox, whose directory may hold the image's files but no git repository.
# Refuses a member's own sandbox when an attributes file of the seed mentions `filter`.
# Raises RuntimeError naming the sandbox and the clone's directory, and ValueError when
# `tips` lacks the hub's branch or `source` is another path. A setup that fails may
# leave the clone's directory partly made: clones are made once, when the swarm starts,
# and a failure there ends the start.
async def make_clone(
    hub: Hub,
    target: GitTarget,
    *,
    source: str | None,
    member: str,
    tips: Mapping[str, str],
    sandbox_name: str,
) -> None:
    if hub.branch not in tips:
        raise ValueError(
            f"git channel: a clone needs the hub's branch {hub.branch!r} among the branches it fetches."
        )
    if source is not None and source != hub.path:
        raise ValueError(
            f"git channel: a shared clone reads the task's directory {hub.path!r}, not {source!r}."
        )
    where = f"git channel: the clone {target.dir!r} in sandbox {sandbox_name!r}"
    bound = _bound(target, where)
    # refused, if at all, only once the layout checks have passed
    filtered = await _seed_filters(hub) if source is None else None
    links = await _seed_has_links(hub)
    unreadable = links if isinstance(links, str) else None
    # where seeding found the task, whatever directory the member's commands start in;
    # a task directory that did not exist then, resolved as seeding resolved it
    task = (
        hub.task_dir or _check_local_path(target.sandbox, source, where) or source
        if source
        else ""
    )
    result = await _start_call(
        _sh(
            target.sandbox,
            _CLONE,
            _shell_path(bound.dir),
            _shell_path(task) if task else "",
            hub.base or "",
            member,
            f"{member}@inspect-swarm.invalid",
            ORIGIN_URL,
            filtered or unreadable or "",
            "1" if links is True else "",
            user=target.user,
            # from /, since the sandbox's working directory may be one the member cannot
            # enter; a relative path lies in that working directory
            cwd="/"
            if bound.dir.startswith("/") and (not task or task.startswith("/"))
            else None,
        ),
        f"{where} could not be made",
    )
    if not result.success:
        raise RuntimeError(f"{where} {_message(result)}")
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
            _OWN_GIT + _CHECKOUT,
            hub.branch,
            hub.seed,
            user=bound.user,
            cwd=bound.dir,
        ),
        failure,
    )
    if not result.success:
        raise RuntimeError(f"{failure}: {_message(result)}")


# Why a member's own sandbox cannot take the seed, or None: the text `filter` appears
# in one of the seed's `.gitattributes` files, in any letter case. The sandbox's files
# may hold content its image put in place through a filter, as Git LFS's assets are,
# which the clone's checkout would replace with the files as committed. When the host
# cannot read them, that is the reason.
async def _seed_filters(hub: Hub) -> str | None:
    try:
        names = await _host_git(
            hub.git_dir, "ls-tree", "-r", "-z", "--name-only", hub.seed
        )
        for name in names.split(b"\0"):
            # in any letter case, which a file system that ignores case opens too
            if posixpath.basename(name).lower() != b".gitattributes":
                continue
            path = os.fsdecode(name)
            text = await _host_git(
                hub.git_dir, "cat-file", "blob", f"{hub.seed}:{path}"
            )
            if b"filter" in text:
                return f"is in a member's own sandbox, and the seed's {path!r} mentions filter: the sandbox may hold content its image put in place through a filter such as Git LFS's, which the clone would replace with the files as committed; give the member a shared sandbox"
        return None
    except (_GitError, TimeoutError, OSError) as ex:
        return f"is in a member's own sandbox, which cannot take the seed unchecked, and git on the host could not read the seed's attributes: {type(ex).__name__}: {ex}"


# whether the seed has a symbolic link, or, when git on the host cannot read the seed,
# why the clone cannot take it
async def _seed_has_links(hub: Hub) -> bool | str:
    try:
        entries = await _host_git(hub.git_dir, "ls-tree", "-r", "-z", hub.seed)
    except (_GitError, TimeoutError, OSError) as ex:
        return f"cannot take the seed unchecked: git on the host could not read the seed: {type(ex).__name__}: {ex}"
    return any(entry.startswith(b"120000 ") for entry in entries.split(b"\0"))


# Fetch

# Reports what the clone holds of the hub: refuses when the clone lacks the base, then
# prints the commits among the hub's tips and the tips of the clone's own and
# `origin/*` branches that it holds.
# $1 the base (empty without one), then the hub's branch tips.
_FETCH_PROBE = r"""
set -u
base=$1; shift
if [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "this clone no longer holds the shared repository's base commit $base, so it cannot fetch or push"
  exit 3
fi
tips=$(git for-each-ref --format='%(objectname)' refs/heads/ refs/remotes/origin/) || exit 1
list=$(printf '%s\n' "$@")
[ -z "$tips" ] || list="$list
$tips"
types=$(printf '%s\n' "$list" | git cat-file --batch-check='%(objectname) %(objecttype)') || exit 1
have=$(printf '%s\n' "$types" | sed -n 's/^\(.*\) commit$/have \1/p') || exit 1
[ -z "$have" ] || printf '%s\n' "$have"
"""

# Refuses when the base's objects or the history after it are incomplete (a shallow
# boundary after the base included), then moves the clone's `origin/*` refs given on
# stdin, a `<ref> <tip>` line each, to their tips, running no hook: makes a ref that is
# missing, moves one only forward, to a tip that descends from it, and leaves every
# other ref as it is. Fails, changing nothing, unless it reads all the request's lines,
# each with a whole tip. The hub's branches never move back and are never deleted, so
# a fetch's update that runs late or twice can only move a ref to a commit the hub had.
# Each change is made only from the value read, in one transaction, which also checks
# that each ref already at its tip is still there; when git fails it, the refusal
# gives git's reason. Refuses, changing nothing, when a ref is symbolic, its target
# gone or not, is at an object that is not a commit, or is at a commit its tip does not
# descend from, as when the member moved it; fails with git's reason, changing nothing,
# when git cannot read a ref's object or compare it with its tip. Whether a ref is symbolic is what the plan
# saw: a ref the member makes symbolic after that, still at the value read, is
# replaced by a plain ref at the new tip, which is still a forward move.
# $1 the base (empty without one), $2 the number of refs, then the hub's tips.
_FETCH_APPLY = r"""
set -u
base=$1 count=$2; shift 2
input=$(cat) || exit 1
if [ -n "$base" ] && ! git rev-list --objects --no-walk "$base" -- > /dev/null 2>&1; then
  echo "this clone lacks objects of the shared repository's base commit $base, so it cannot hold the shared branches"
  exit 3
fi
git rev-list --objects "$@" ${base:+--not "$base"} -- > /dev/null || exit 1
shallow=$(git rev-parse --git-path shallow) || exit 1
if [ -s "$shallow" ]; then
  after=$(git rev-list "$@" ${base:+--not "$base"} --) || exit 1
  # git reads a line's first 40 characters as an object ID, in either letter case
  marks=$(awk '{ print tolower(substr($0, 1, 40)) }' "$shallow") || exit 1
  marked=$(printf '%s\n' "$after" | grep -xF -e "$marks")
  [ $? -le 1 ] || exit 1
  # a marked commit with parents, which the commit's own object names, hides them;
  # a marked root commit hides nothing
  for c in $marked; do
    raw=$(git cat-file commit "$c") || exit 1
    second=$(printf '%s\n' "$raw" | sed -n 2p) || exit 1
    case $second in
      "parent "*) echo "this clone's history is shallow after the shared repository's base commit, so it cannot hold the shared branches' history"; exit 3 ;;
    esac
  done
fi
current=$(git for-each-ref --format='h %(refname) %(objectname) %(symref)' refs/remotes/origin/) || exit 1
# symbolic refs whose target is gone, which git does not list; such a ref is a loose
# file, never a packed ref, and git reads any that starts with `ref:` as one
loose=$(git rev-parse --git-path refs/remotes/origin) || exit 1
dangling= links=
if [ -d "$loose" ]; then
  dangling=$(cd "$loose" && grep -rl '^ref:' .)
  [ $? -le 1 ] || exit 1
  # git can store a symbolic ref as a symbolic link
  links=$(cd "$loose" && find . -type l) || exit 1
fi
# each wanted ref, its tip, its current value (- when missing) and whether it is
# symbolic; a line without a whole tip is left out, and then the count below fails
# every input of the plan is made, and checked, before the plan reads it
symbolic=$(printf '%s\n%s\n' "$dangling" "$links" | sed -n 's|^\./\(..*\)|s refs/remotes/origin/\1|p') || exit 1
wanted=$(printf '%s\n' "$input" | sed 's/^/w /') || exit 1
plan=$(awk '
  $1 == "h" { old[$2] = $3; sym[$2] = $4; next }
  $1 == "s" { sym[$2] = "dangling"; next }
  $1 == "w" && NF == 3 && index($2, "refs/remotes/origin/") == 1 && length($3) == 40 && $3 !~ /[^0-9a-f]/ {
    print $2, $3, ($2 in old ? old[$2] : "-"), ($2 in sym && sym[$2] != "" ? "sym" : "-") }' <<EOF
$current
$symbolic
$wanted
EOF
) || exit 1
planned=$(printf '%s\n' "$plan" | grep -c .)
[ $? -le 1 ] || exit 1
if [ "$planned" != "$count" ]; then
  echo "the fetch's request reached git incomplete, so the fetch changed nothing; fetch again" >&2
  exit 1
fi
nl='
'
updates=
while read -r ref tip old sym; do
  [ -n "$ref" ] || continue
  if [ "$sym" != - ]; then
    echo "this clone's $ref is a symbolic ref, so the fetch cannot move it to the shared branch's tip $tip; delete it (git update-ref -d --no-deref $ref) and fetch again"
    exit 3
  fi
  if [ "$old" = - ]; then
    updates=${updates:+$updates$nl}"create $ref $tip"
  elif [ "$old" = "$tip" ]; then
    updates=${updates:+$updates$nl}"verify $ref $tip"
  else
    # git would compare the commit a tag names, and the fetch would replace the tag
    if ! kind=$(git cat-file -t "$old" 2>&1); then
      printf '%s\n' "could not read the object this clone's $ref is at ($old): $kind" >&2
      exit 1
    fi
    if [ "$kind" != commit ]; then
      echo "this clone's $ref is at $old, which is a $kind and not a commit, so the fetch, which only moves origin's refs forward, cannot move it; delete it (git update-ref -d $ref) and fetch again"
      exit 3
    fi
    # git exits 1 for history that does not build on the ref, and otherwise fails with
    # its own reason
    errors=$(git merge-base --is-ancestor "$old" "$tip" 2>&1)
    case $? in
      0) ;;
      1)
        echo "this clone's $ref is at $old, which the shared branch's tip $tip does not build on, so the fetch, which only moves origin's refs forward, cannot move it; fetch again, and if it still fails, delete it (git update-ref -d $ref) and fetch"
        exit 3 ;;
      *) printf '%s\n' "could not tell whether this clone's $ref ($old) is on the shared branch's history: $errors" >&2; exit 1 ;;
    esac
    updates=${updates:+$updates$nl}"update $ref $tip $old"
  fi
done <<EOF
$plan
EOF
# the commands as checked, from the shell itself, with no other command to fail; a ref
# that changed since the plan read it, as an earlier fetch still running can move one,
# fails the transaction
if ! errors=$(git -c core.hooksPath=/dev/null update-ref --no-deref --stdin 2>&1 > /dev/null <<EOF
$updates
EOF
); then
  # git's reason, on the one line the tool reports
  reason=$(printf '%s\n' "$errors" | sed 's/^fatal: //' | tr -s '\n' ' ')
  echo "git could not update this clone's origin refs: ${reason% }; if one changed while the fetch ran, fetch again" >&2
  exit 3
fi
"""


# Brings every hub branch into the clone as `origin/<branch>`, with the objects it
# lacks, moving each such ref only forward and deleting none. The transfer leaves out
# what the hub's tips and the clone's branch tips that both hold reach. Raises
# ToolError when the clone lacks the base, its objects or the history after it, when an
# `origin/*` ref is not on its branch's history, or when the transfer fails, and
# ValueError given no branches.
async def fetch(hub: Hub, target: GitTarget, tips: Mapping[str, str]) -> None:
    if not tips:
        raise ValueError("git channel: a fetch needs the hub's branches; it got none.")
    target = _tool_target(target, "fetch")
    # the branches as they are now, for the whole fetch
    tips = dict(tips)
    wants = sorted(set(tips.values()))
    probe = await _tool_sh(target, _FETCH_PROBE, hub.base or "", *wants, action="fetch")
    held = {
        rest
        for kind, rest in _pairs(probe.stdout)
        if kind == "have" and _SHA1.fullmatch(rest)
    }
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
        str(len(tips)),
        *wants,
        input="".join(
            f"refs/remotes/origin/{branch} {tip}\n" for branch, tip in tips.items()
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
# the branch's own ref, never another that git's revision rules would also accept, by
# its name as stored, which a file system that ignores letter case would not match
refs=$(git for-each-ref --format='%(objectname) %(refname)' "refs/heads/$branch") || exit 1
ref=$(printf '%s\n' "$refs" | want="refs/heads/$branch" awk '$2 == ENVIRON["want"] { print $1 }') \
  || exit 1
[ -n "$ref" ] || { echo "the clone has no branch named $branch"; exit 3; }
# the object the branch names, which git's revision rules would peel when it is a tag
kind=$(git cat-file -t "$ref") || exit 1
[ "$kind" = commit ] \
  || { echo "the clone's branch $branch is at $ref, which is a $kind and not a commit; point it at a commit"; exit 3; }
tip=$ref
echo "branch $branch"
echo "tip $tip"
not=
for c in "$@"; do
  if git cat-file -e "$c^{commit}" 2>/dev/null; then echo "have $c"; not="$not ^$c"; fi
done
out=$(git rev-list --boundary "$tip" $not --) || exit 1
new=$(printf '%s\n' "$out" | grep -c '^[^-]')
[ $? -le 1 ] || exit 1
boundary=$(printf '%s\n' "$out" | sed -n 's/^-/boundary /p') || exit 1
echo "new $new"
[ -z "$boundary" ] || printf '%s\n' "$boundary"
git for-each-ref --format='common %(objectname)' refs/heads/ refs/remotes/origin/ || exit 1
"""

# Packs the commits from the tip that the hub commits on stdin do not reach, with their
# objects, into a new temporary directory outside the clone's working tree. Prints the
# directory and the pack's size. Fails, packing nothing, unless it reads all the
# request's lines, each a whole commit ID.
# $1 the temporary directory's name, $2 the tip, $3 the number of hub commits.
_PUSH_PACK = (
    _SCRATCH_ROOT
    + r"""
set -u
root=$(scratch_root .) || { printf '%s\n' "no temporary directory: $root"; exit 1; }
tmp=$root/$1 tip=$2
input=$(cat) || exit 1
# a line without a whole commit ID is left out, and then the count below fails
not=$(printf '%s\n' "$input" | awk 'length($0) == 40 && $0 !~ /[^0-9a-f]/ { print "^" $0 }') || exit 1
held=$(printf '%s\n' "$not" | grep -c .)
[ $? -le 1 ] || exit 1
if [ "$held" != "$3" ]; then
  echo "the push's request reached git incomplete, so the push sent nothing; push again" >&2
  exit 1
fi
mkdir -m 700 "$tmp" || exit 1
printf '%s\n' "tmp $tmp"
# without bitmaps, which would leave out every object the base reaches, history
# before it included, which the shared repository does not hold
git -c pack.useBitmaps=false pack-objects -q --revs --stdout > "$tmp/push.pack" <<EOF || exit 1
$tip
$not
EOF
size=$(wc -c < "$tmp/push.pack") || exit 1
echo "size $((size))"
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
    target = _tool_target(target, "push")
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
            str(len(held)),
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
        await _remove(target.sandbox, target.user, name, outside=".", cwd=target.dir)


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
root=$(scratch_root "$path") || { printf '%s\n' "no temporary directory: $root"; exit 1; }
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
      printf '%s\n' "could not check that $p, which the result deletes, is gone: $dir cannot be searched" >&2
      exit 1
    fi
    case $rest in
      */*) entry=$dir/${rest%%/*} rest=${rest#*/} ;;
      *) entry=$dir/$rest rest= ;;
    esac
    if [ -n "$rest" ]; then
      if [ -L "$entry" ] \
        && [ "$(git --literal-pathspecs ls-tree "$RESULT" -- "${entry#./}" | cut -c1-7)" != "120000 " ]; then
        printf '%s\n' "could not remove $p, which the result deletes: ${entry#./} is a symbolic link the result does not have" >&2
        exit 1
      fi
      if [ -L "$entry" ] || [ ! -d "$entry" ]; then break; fi
      dir=$entry
      continue
    fi
    if [ -L "$entry" ] || { [ -e "$entry" ] && [ ! -d "$entry" ]; }; then
      printf '%s\n' "could not remove $p, which the result deletes" >&2
      exit 1
    fi
    if [ -d "$entry" ] && [ "$(git cat-file -t "$RESULT:$p" 2>/dev/null)" != tree ]; then
      printf '%s\n' "a directory is at $p, which the result deletes" >&2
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
    name = _scratch_name()
    deadline = anyio.current_time() + timeout
    # set once the write's sandbox command is sent, which alone makes scratch there
    sent = anyio.Event()
    with anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(timeout):
                await _final_write(hub, result, name, sent)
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
            if sent.is_set() and left > 0:
                await _remove(
                    hub.sandbox,
                    None,
                    name,
                    within=left,
                    outside=_shell_path(hub.path),
                    default=True,
                )


async def _final_write(hub: Hub, result: str, name: str, sent: anyio.Event) -> None:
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
    sent.set()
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


# Raises RuntimeError when the result has a path the seed does not that is the same as
# another path the seed or the result has under full Unicode case folding and
# canonical normalization: on a file system that ignores letter case, as macOS's
# usually does, the two name one entry. The comparison runs in a worker thread, so
# that the caller's deadline ends it on time whatever the trees' size.
async def _check_case_renames(hub: Hub, result: str) -> None:
    seed, kept = [
        await _host_git(
            hub.git_dir, "ls-tree", "-r", "-t", "-z", "--name-only", tree, bounded=False
        )
        for tree in (hub.seed, result)
    ]
    error = await anyio.to_thread.run_sync(
        _case_rename_error, seed, kept, abandon_on_cancel=True
    )
    if error is not None:
        raise RuntimeError(error)


# the refusal for two trees' paths, each as `git ls-tree -r -t -z --name-only` lists
# them, or None
def _case_rename_error(seed_names: bytes, kept_names: bytes) -> str | None:
    seed, kept = [
        {name.decode(errors="surrogateescape") for name in names.split(b"\0") if name}
        for names in (seed_names, kept_names)
    ]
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
            return f"the result adds {new!r} beside {old!r}, which matches it under Unicode case folding or normalization, and the final write does not support that."
        return f"the result renames {old!r} to {new!r}, a change that only Unicode case folding or normalization tells apart, which the final write does not support."
    return None


# the first two of `git ls-tree -r -t -z --name-only`'s paths that match under the
# folding below, or None
def _folding_twins(names: bytes) -> tuple[str, str] | None:
    seen: dict[str, bytes] = {}
    for name in filter(None, names.split(b"\0")):
        other = seen.setdefault(_folded(name.decode(errors="surrogateescape")), name)
        if other != name:
            return other.decode(errors="replace"), name.decode(errors="replace")
    return None


# a path as a file system that ignores letter case and Unicode normalization sees it:
# full Unicode case folding, which can map one character to several, of its canonical
# decomposition
def _folded(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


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


# The start of every script run in a clone: refuses a clone with no git directory of
# its own, and points git at that one and its working tree at the clone's directory, so
# that git never looks for a repository above the clone's directory. x ends the
# directory's name, so that a name ending in a line break is kept whole. Then refuses a
# partial clone, whose git would fetch the objects the channel asks about from
# elsewhere.
_OWN_GIT = (
    _PARTIAL_CLONE
    + r"""
if [ ! -d .git ] || [ -L .git ]; then
  printf '%s\n' "this clone has no .git directory of its own, so the channel will not run git there"
  exit 3
fi
# git reads refs, objects and settings from the repository a commondir file names
if [ -e .git/commondir ] || [ -L .git/commondir ]; then
  printf '%s\n' "this clone's .git takes its refs and objects from another repository (.git/commondir), so the channel will not run git there; remove that file"
  exit 3
fi
here=$(pwd -P && echo x) || exit 1
here=${here%?x}
GIT_DIR=$here/.git GIT_WORK_TREE=$here
export GIT_DIR GIT_WORK_TREE
if partial_clone; then
  printf '%s\n' "this clone is a partial clone (extensions.partialClone, remote.<name>.promisor or remote.<name>.partialCloneFilter), whose git can fetch objects from elsewhere, so the channel will not run git there; remove those settings"
  exit 3
fi
"""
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
            _OWN_GIT + script,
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
        # nothing can be below it, so git reads no ignore or attributes file there
        XDG_CONFIG_HOME=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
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
