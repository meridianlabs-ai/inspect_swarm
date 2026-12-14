# Inspect Swarm: a git channel

## Overview

With `channels=[git()]`, every member of a swarm works in a git repository of its own, a clone of one shared repository that the swarm keeps outside every sandbox. Nothing moves between members on its own. A member uses the git CLI for everything local (commit, branch, merge, rebase, resolving conflicts) and two channel tools for what crosses to the shared repository: `git_fetch` brings its branches into the clone as `origin/<branch>`, and `git_push` sends one branch there. A push must fast-forward the shared branch; when a peer has pushed first, the push is refused, and the member fetches, merges or rebases, resolves the conflicts git reports, and pushes again. The harness never merges and never writes a member's working tree after creating it.

The shared repository starts from the files in the task's directory (`path`, `/workspace` by default). When every member has ended, the files where the tip of the team's branch (`main` by default) differs from that start are written into `path` from a git directory of the harness's own, leaving every other file as it was, so a scorer reads the team's pushed work there. When `path` is a git repository, the shared repository keeps its commit ids, the final write leaves its `.git` untouched, and a scorer can diff the result against the task's own history; when it is not, the team starts from a first commit of the files there. Every push is a record on the swarm's bus, attributed to its member and listing its commits and files, and the shared repository saved with the sample records which member made each push; every fetch is a read of the pushes it delivered. The same mechanism serves a shared sandbox, users isolation, per-member sandboxes and bridged members.

## Why

Ransom asked for a git channel alongside the git-backed filesystem design (`swarm-git-filesystem.md`): "This would not sync automatically like the existing design. Instead the agents would have tools (or just use a CLI) to perform git actions." (decision: Ransom, 2026-12-08)

- **Members that collaborate the way coding agents are trained to.** Claude Code, Codex and native agents with a shell already use branches, commits, merges and conflict resolution. A channel in which sharing is a deliberate push and integrating a deliberate fetch and merge tests whether agents coordinate well with the workflow human teams use, which the git-backed filesystem's automatic sync hides from them.
- **Who changed which file, when, and what** ([Channels: shared files are observed, not recorded](../docs/channels.qmd#shared-files-are-observed-not-recorded)). Every change that reaches a peer or the scorer through the channel arrives in a push that names its member, its commits and its files, whatever made the change (a tool call, a redirect, a script), in every topology. Changes that bypass the channel (a direct write into `path` or a peer's clone where the topology allows it) are not recorded ([Security](#security)).
- **Bridged members.** The git-backed filesystem syncs at turn boundaries, which a bridged CLI does not have, so it refuses bridged members. A channel whose sharing is a tool call needs no boundaries.

## Goals and non-goals

Goals:

- A `@swarm_channel` factory, `git()`, with plain-value configuration, that gives each member a clone of one shared repository and the tools to fetch from and push to it.
- Conflicts surfaced and resolved by members with git's own mechanisms; the shared repository's branches only move forward.
- Where `path` is a git repository, members' clones that keep its commit ids and history, so `git log`, `git blame` and diffs against the task's commits work in them, and a `path` whose own repository a scorer uses unchanged.
- One mechanism for the shared sandbox, users isolation, per-member sandboxes and bridged members.
- Evidence of every push and fetch through the swarm's bus, and the shared repository saved with the sample, naming the member that made each push.

Non-goals:

- **Automatic syncing** of any kind: the git-backed filesystem design's job.
- **Recording work that is never pushed.** Changes a member keeps in its own clone reach no one and are not recorded.
- **Tools for local git operations.** Committing, merging and resolving conflicts are the CLI's.
- **Containment**, which the topology decides ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).
- **Changing the `filesystem` channel**, which stays the default.
- **Designing inspect_ai's per-sample log parts.** Saving the shared repository assumes inspect_ai can store a binary part with a sample in an `.eval` log, as the git-backed filesystem design does.

## Current behaviour

### Channels, the bus and the runtime

- A channel with records (`src/inspect_swarm/_channel/_channel.py`) sets `name` and `prefix`; its tools hand the bus a `Draft`, and the bus calls the state's `validate()`, `admit()` and `apply()` with no `await` between them, writing `sent` evidence for accepted sends and `admit()` refusals and `delivered` evidence for applied records (`SwarmBus.deliver()` in `src/inspect_swarm/_bus/_bus.py`). A tool whose result depends on records reports them with `bus.read(name, records, depends_on=...)`, which the critical path links (`ChannelRun.bus`).
- `reach="member"` gives a channel's tools to nested loops a member gives `swarm_tools()` (`Channel.reach`).
- Communication metrics are counted per member and per channel with records from that evidence (`_comm_metrics()` in `src/inspect_swarm/_metrics.py`), so a new channel with records gets record and read counts with no new fields.
- No channel has a hook when the swarm starts or ends. The runtime has such points for users isolation: `setup_isolation()` runs before the controller starts (`execute()` in `src/inspect_swarm/_swarm.py`), with the time cap derived after it, and the census runs once every member has ended and been reaped (`_census()` in `src/inspect_swarm/_controller/_control.py`).
- Under users isolation each member runs inside `member_identity()` (`src/inspect_swarm/_isolation.py`), which enters inspect_ai's `sandbox_identity(user, cwd=home, sandbox=...)`: built-in tools and custom tools' sandbox calls that name no user run as the member, starting in its home. Without isolation members run as the sandbox's default user, starting in the sandbox's working directory.
- Bridged members get channel tools only through `swarm_bridged_tools()` (`src/inspect_swarm/_bus/_bridged.py`), which serves `messages` and `shared_memory` from a table of tool declarations per channel; `swarm()` refuses a bridged member beside any other channel with records (`_check_bus_channels()` in `_swarm.py`).
- A member that chooses its own name is refused beside any channel but `filesystem` (`_check_chosen_names()` in `_swarm.py`).
- A result contract's verifier checks submissions while the swarm runs (`_take_verdict()` in `_controller/_control.py`).
- A swarm's stop closes the bus before the grace period, so every delivery after it is refused (`SwarmRun.stop()`, `SwarmBus.deliver()`); the default budget's caps stop the swarm under any `stop` setting ([Budget](../docs/budget.qmd)).
- The census and the final step run only when the run ended without an error (`SwarmRun.run()`). A failure in the swarm's teardown is raised as the sample's error, unless an error or cancellation is already escaping, which keeps the failure as a note. Inspect scores a sample that ended on a limit, including a working limit or an operator's interrupt delivered as a cancellation (`src/inspect_ai/_eval/task/run.py` in inspect_ai).
- Reaping a member is bounded twice, by its exec's timeout and by a wall-clock bound past that for a provider that overruns it, and ends `ok`, `survivors`, `timeout` or `error`; any but `ok` sets the record's `isolation_incomplete`, and the task's scorer still runs (`reap_member()` in `src/inspect_swarm/_isolation.py`, [Isolation](../docs/isolation.qmd)). A provider's exec need not have a timeout of its own: the `local` provider's defaults to none.
- Inspect's sandbox limits cap a file read from a sandbox at 100 MiB and a command's output at 10 MiB by default (`inspect_ai.util._sandbox.limits`).
- The `local` sandbox resolves a relative path under its per-sample temporary directory (`LocalSandboxEnvironment`).

### Who would use it

No task in this repository or the satellite checkouts (inspect_evals, inspect_swe, inspect_flow, inspect_scout) builds a swarm. The examples use a shared sandbox with the `filesystem` channel (`examples/shared_sandbox.py`) and per-member sandboxes with a `/workspace` volume (`examples/proof_swarm.py`). The obvious first users of a git channel are repository tasks in the shape of inspect_evals' SWE-bench: the sandbox holds the project at `/testbed` as a git repository whose `HEAD` is the official image's setup commit on top of the instance's base commit, and the scorer runs `git add -A; git diff --cached <start commit>` there and `git checkout <base commit> <test files>` before running tests (`swe_bench_scorer()` and `get_eval_script()` in `src/inspect_evals/swe_bench/scorers.py`). Such a scorer needs `path`'s own repository with the task's history, the team's files on disk and the in-tree build outputs; it rebuilds the index itself with `git add -A`, and its patch is only logged, since the score comes from the tests. Those repositories' histories are hundreds of megabytes, over the sandbox's read limit.

### Git *(spike)*

Checked with git 2.43 on the host, in throwaway scripts:

- A bare repository can hold a commit without its ancestors (a pack of the commit and its whole tree, the commit listed in its `shallow` file) and pass `git fsck --strict`. A bundle made from it claims a complete history and cannot be cloned, so a shallow history cannot be sent.
- Bundles whose prerequisite is that boundary commit work both ways, checked in a quarantine object store; conflicts between two clones leave markers, as in any clone. A history that reaches the task's commits other than through the boundary cannot cross: with task history A→B and B the boundary, `main` merged with a topic forked at A fast-forwards B, but its bundle needs A.
- A bundle cannot be empty: moving or creating a branch at commits the other side already holds transfers no objects, and `git bundle create` refuses it.
- A ref outside `refs/heads` naming an annotated tag object (tagger the member, the commit the push's new tip) travels in a bundle of the hub's refs after the base and back out of it, and a clone of the hub does not fetch it.
- A remote whose URL is a path that does not exist makes `git push` and `git fetch` fail at once with git's error naming that path, without touching the network.
- A final write can run from a throwaway git directory outside `path`, with `path` as its working tree and none of `path`'s configuration. `path`'s repository had a filter driver, an fsmonitor command, a `post-checkout` hook, sparse checkout and `core.sharedRepository=0666`. The scratch git directory borrowed `path`'s objects, fetched the result from a bundle whose prerequisite is the base, set its index to the seed's tree and reset index and working tree to the result's: none of the configured commands ran; `path`'s index and `HEAD` were byte-identical afterwards; ignored build outputs and untracked files stayed; a file the result deleted was gone; and the scorer's `git add -A; git diff --cached <start>` and `git checkout <base> <test files>` then worked unchanged. A file the result force-added past `.gitignore` was on disk but not in that patch. In a repository with `core.autocrlf=true` and `core.fileMode=false`, writing only the paths that differ between seed and result left every other file's bytes, mode and timestamp unchanged, and the scorer's patch listed exactly the team's edit, new file and deletion.

### Tests and CI

Tests marked `slow` need Docker and run only with `--runslow` (`tests/conftest.py`); no workflow in `.github/workflows` passes it.

## Design

### At a glance

```python
from inspect_ai.agent import react
from inspect_ai.tool import bash

from inspect_swarm import git, leaderless, member, messages, swarm, swarm_tools

solver = swarm(
    members=member(react, args={"tools": [bash(), swarm_tools()]}, count=3),
    controller=leaderless(stop="end"),
    channels=[git(path="/testbed"), messages()],
)
```

The sandbox has `git`, the task's project is at `/testbed`, and the sandbox's working directory is elsewhere, since members start there (below). Each member works in its own clone (`/scratch/<member>/work` in a shared sandbox) with the git CLI, calls `git_fetch` and `git_push` to share, and is told that the team's result is `main` on the shared repository. When every member has ended, every file the team changed from the seed is written into `/testbed` as it is at the tip of `main`, the rest and its `.git` untouched, and the scorer stages and diffs them against the task's commits as it would a single agent's work. Members run to their end (`stop="end"`), as for any task scored on a shared artifact. Pushes are accepted only until the swarm's stop begins (a budget or time cap, or the controller's stop, under any `stop` setting): the grace period after it lets members finish calls in flight, not push, so work not pushed by then is not in the result.

### Configuration

```python
# src/inspect_swarm/_channel/git.py
@swarm_channel
def git(
    path: str = "/workspace",
    branch: str = "main",
) -> Channel:
    ...
```

- **`path`**: a normalised directory in the sample's default sandbox, which seeds the shared repository when the swarm starts and receives the team's result when it ends ([The end of the swarm](#the-end-of-the-swarm)). A relative one resolves as Inspect's sandbox calls resolve it.
- **`branch`**: the shared branch whose tip is the team's result, and the branch each member's clone starts on. A hub branch name ([The shared repository](#the-shared-repository)).

A push needs no size limit of its own: what it transfers is bounded by the sandbox's file-read limit ([The tools](#the-tools)), and a member chooses what it commits.

The arguments are plain values, so arms that differ in any are distinct in an eval set. The channel has `name="git"`, `prefix="g"` and `reach="member"`.

`git()` and `swarm()` refuse at construction, with `ValueError` naming the argument:

- a `path` that is not normalised, or a `branch` that is not a hub branch name (`branch="Main"` is refused);
- the channel beside the `filesystem` channel, since both tell members where their working files are;
- the channel beside an `artifact_result()` with a verifier, which would check `path` during the run, when it holds only the seed;
- a member named `.` or `..`, whose clone would not be a directory of its own (and the swarm refuses at start any two members whose clone directories would be the same directory, as names a filesystem treats as equal can be), and a member whose name git cannot use in a commit identity (containing `<`, `>` or a newline). Members that choose their own names are refused already.

The swarm refuses when it starts, with `RuntimeError` naming the sandbox or path: a host (the swarm's own process) that is not Linux or macOS, since the hub lives on its filesystem (Windows users run the swarm under WSL) (decision: Ransom, 2026-12-09); no `git` on the host or in a sandbox the channel uses, or one older than the minimum the implementation supports (named in the error and the user docs); a `path` that exists and is not a directory; a `path` inside a git repository but not its top level, or whose `.git` is not a directory; a repository at `path` whose object format is not SHA-1; a seed whose tree holds a gitlink (submodules are not supported); a base or seed whose transfer to the host, or from it to a member's sandbox, does not fit the sandbox's limits, named with its size and the limit; a member sandbox whose repository at `path` lacks the base commit ([History](#history)); with a sandbox per member, a default sandbox that is a member's own or that any sandbox name a member can reach resolves to (compared by environment, so another name for the default counts), since `path` there must be the task's repository and never a member's clone ([Sandbox topologies](#sandbox-topologies)); and `path` in two sandboxes the channel uses that share backing storage (a volume mounted at `path` in both), since the task's `path` and each member's clone must be separate (how the start detects it is the implementation's); a `branch` that cannot coexist with a local branch a member's clone keeps (`main/team` beside the task's `main`): every local branch of the repository at `path` in a member's own sandbox, and in a shared sandbox the branch a clone inherits from `path`'s checked-out one, since those branches are kept, never renamed or deleted; under users isolation, isolation in a sandbox other than the default one, which holds `path` (compared by environment, since names can be aliases), a default sandbox whose default user is not root (seeding and the scorer run as that user in `path`, which must be root's), a member that cannot read `path`'s repository, a `path` that is, or lies below, a directory members could write or redirect, and a `path` containing any entry a member could write (one not owned by root, or writable by group or others) ([The end of the swarm](#the-end-of-the-swarm)); in a shared sandbox, a resolved `path` that is, contains or lies inside the clones' tree or a `rw` share; in a shared sandbox without users isolation, a sandbox whose default working directory is `path` or lies inside it, since members start there and a member that forgot to change into its clone would edit the task's files directly, unrecorded, surviving the final write wherever the team's change does not touch them (inspect_evals' SWE-bench sandbox sets `working_dir: /testbed`, so a swarm task built on it sets another); and in the `local` sandbox, a `path` that is absolute or resolves, symbolic links included, outside the sample's directory.

### Tools or CLI

Members use **both**, split where git itself splits: every git operation that does not reach another repository (all but `fetch`, `pull`, `push` and their kin) is local and needs nothing from the swarm, so members run it with the git CLI through whatever shell tool they have; the two operations that cross to another repository are channel tools.

- The shared repository is in the swarm's host process, which no sandbox can reach; every way to give the CLI a remote loses attribution or the checks, or needs network or a helper in every image ([Alternatives considered](#alternatives-considered)).
- As tools, a push is attributed by the runtime, checked before any peer can fetch it and carried through the bus with its evidence, in every topology, with nothing in the image but `git`.

Each clone's `origin` remote has a URL that is a path that does not exist and whose name tells the member to use the tools, so a CLI `git fetch`, `git pull` or `git push` fails at once with that path in git's error. `git()` needs members that can run commands in their sandbox; a member without a shell tool can fetch but has nothing to commit.

### The shared repository

The shared repository, the *hub*, is a bare git repository in a temporary directory of the swarm's host process, one per swarm run, owned by the harness and removed when the run ends, after it is saved ([Evidence](#evidence)). Its configuration and hooks are the harness's, and git reads no attributes, hooks or configuration from its content. Members reach it only through the tools, except in the `local` sandbox ([Sandbox topologies](#sandbox-topologies)). Commits move between the hub and sandboxes through the provider's exec and file calls, each bounded by Inspect's sandbox limits; an update whose commits the other side already holds moves a branch and transfers nothing.

During the run the hub holds branches only. A branch is created by a member's first push to it and moves only forward: a push that is not a fast-forward of the branch's current tip is refused, and no tool deletes a branch or pushes a tag. So everything ever pushed stays in the hub's history. A hub branch name is a valid git branch name of bounded length made only of `a-z`, `0-9`, `.`, `_`, `-` and `/`, so on the Linux and macOS hosts the swarm runs on ([Configuration](#configuration)) two names are equal only when identical, whatever the host's filesystem treats as the same name. Since branches are never deleted, every branch name must be able to coexist with every other, and git's directory rule is the only one left: a name that is a directory of another (`feature` beside `feature/subtask`) is refused. A push of `Fix-Login` or `JIRA-123` is refused with a message naming the allowed characters, and the member renames its branch. Local branches a clone inherits from the task's repository may have any name; the start's check of `branch` against them is unchanged.

**Push records.** The saved hub holds one record per committed push, including one that moved a branch to commits the hub already held and transferred nothing, written by the harness from the bus's push records: a ref of its own, `refs/swarm/pushes/g-<n>`, naming an annotated tag object that points at the push's new tip, whose tagger is the member the runtime bound the push to (`calling_member()`), its name preserved exactly as the runtime gives it (no git identity normalisation, so distinct members never share a tagger), with the push's time, and whose message gives the push id, the branch and its old and new tips. The commits a push put on its branch are those reachable from the new tip and not from the old one, or for a new branch not from the base (every commit of the new tip where there is no base), whether or not the hub already held them through another branch: they say what the member moved onto that branch, not who first brought each commit into the hub. The saving step writes them all just before it saves, after members have settled, so no member can touch one in any topology, and they never reach members' clones. A reader of the saved hub alone can trust the push records for who pushed what; commit authors and committers are claims the member wrote. The bus record stays the evidence of a push and the source of the metrics; the hub's record is a copy of its who, branch and tips. During the run the hub has no push records, and nothing reads them then; if saving fails there are no records, and no saved hub either.

### History

When the swarm starts, before the controller and after users isolation's setup, the swarm seeds the hub from `path` in the sample's default sandbox:

- When `path` is the top level of a git repository with a commit checked out, that commit is the **base**. The **seed** is the base when the working tree matches it, and otherwise one commit on the base holding the working tree as `git add -A` would stage it (ignore rules honoured), authored by the swarm. Seeding reads `path`'s repository and never writes it: its index, `HEAD`, refs and configuration are left as they were, as at the final write.
- Otherwise there is no base, and the seed is a root commit holding `path`'s files as `git add -A` would stage them in a new repository; an absent `path` seeds an empty tree.

The seed is `branch`'s first tip. With a base, the hub holds the seed and the base, each with its whole tree, but none of the base's ancestors: it is shallow at the base. Every repository the channel uses in a sandbox then already holds the base and its history, made inside that sandbox, so transfers between the hub and a sandbox carry only commits after the base. Without a base the hub's history starts at the seed, and a repository that lacks the seed receives it whole.

History is kept for members, not for the scorer: a repository task's scorer reads `path`'s own repository, and a task without one reads the result's files in `path`, whatever the hub holds; members' `git log`, `git blame` and `git diff <task commit>` reach the task's history in every topology, and no task history crosses to the host.

**The ancestry the hub supports.** Every commit reachable from a hub branch has its whole history in the hub down to the base or a root commit, and the base is the only commit of the task's own history before the swarm that the hub holds. A member's commits may build on the base or on anything pushed since, and may start a new root (an orphan branch); a push whose history reaches a commit of the task's own history other than through the base (a branch at a commit older than the base, a topic forked before it, or a merge of one) is refused before it is accepted, naming that commit and saying to rebase the work onto `origin/` followed by the channel's `branch` (`origin/main` by default). Without a base the hub's history is complete, and every push is accepted or refused on the rules of [The tools](#the-tools) alone.

**Filtered content does not cross the channel.** A push carries what git commits, so a file under a filter (Git LFS) travels as its pointer, and the final write, which defines no filter driver, writes that pointer, not the content, for a filtered file the team changes. A filtered file the team leaves alone keeps its content in `path`, since the write does not touch it ([The end of the swarm](#the-end-of-the-swarm)); changing filtered files is not supported, and nothing is refused for it.

The start transfers the base and seed whole, once (to the host, and to each member's sandbox that lacks the seed); every later transfer carries only commits after them.

Seeding runs as the sandbox's default user, before any member starts; the swarm's time cap is derived after seeding and the clones.

### Members' clones

Each member's clone is at a fixed place per topology ([Sandbox topologies](#sandbox-topologies)) and is made for every member when the swarm starts, after seeding, before the controller starts:

- In a shared sandbox it is a local clone of `path`'s repository (sharing or copying its objects, inside the sandbox) when there is a base, and otherwise a new repository; either way it is made as the member's user under isolation, where the member's git accepts `path`'s root-owned repository as its clone source, with that trust limited to that one repository.
- In a member's own sandbox it is the repository already at `path`, which must hold the base when there is one; without a base, where `path` is not a repository there, a new one is made there.
- Every clone then receives the hub's commits after the base, has a local `branch` at the seed with `origin/<branch>` as its upstream, checked out with tracked files forced to the seed's (untracked and ignored files are left as git leaves them), and has a committer identity naming the member.

The channel owns each clone's `origin/*`: when the clone is made and after every fetch, its `origin/<name>` refs are exactly the hub's branches, and refs a clone inherited there from the task repository are removed. Members' local branches and tags are theirs and untouched.

A member that starts later (one a controller wakes on demand) starts at the seed, and its first `git_fetch` brings the rest: a clone is as fresh as its last fetch.

The harness writes a member's working tree only when it makes the clone. After that, nothing but the member changes its files, branches or index: `git_fetch` changes only `origin/*` and the object store. A clone's configuration and hooks are the member's, and the tools run git in it only as the member, during the member's own tool calls.

In a shared sandbox the clone is not `path`, so an environment built against `path` (an editable install) does not see members' changes, and `path`'s ignored files are not in the clone; the user docs say to build an environment local to each clone (a virtualenv inside it), never to install a clone into the environment the task's scorer uses, since the final write restores nothing outside `path`. Without isolation this is a convention: a member that installs its clone into the scorer's environment changes what the scorer imports, and nothing records or undoes it. In a member's own sandbox the clone is `path`, and the image's environment applies.

### The tools

Both tools come with the channel through `swarm_tools()` and, for bridged members, `swarm_bridged_tools(["git"])`. A member's git tool calls run one at a time, whichever of its loops makes them; calls of different members run concurrently.

**`git_fetch()`** takes no arguments. It brings every hub branch (and nothing else from the hub) into the calling member's clone as `origin/<branch>`, with the objects they need, and returns one line per branch that moved since the member's last fetch: the branch, its old and new tips (abbreviated) and the pushes that moved it, by id and member (`main: 3f2a91c..8be0d47 (g-4 alice, g-7 bob)`). It never shows file names or content. Its result reports every push it brought with `bus.read("git", ...)`, so the member's later work depends on them in the critical path. A fetch is a branch update with whatever transfer it needs, possibly none: a hub branch at commits the clone already holds (one a peer created at the seed) appears in `origin/*` like any other. After a fetch the clone holds every commit of every hub branch, whatever it held before, as long as it holds the base; a clone that no longer holds the base cannot fetch or push, and both tools say so.

**`git_push(branch: str | None = None)`** sends the member's local `branch` (by default the branch checked out in its clone) to the hub's branch of the same name. A push is likewise a branch update with whatever transfer it needs: moving hub `main` to a commit already pushed on another branch, or creating a branch at the seed, transfers nothing and is a push like any other, with its record. The push succeeds when the hub branch does not exist yet or its tip is an ancestor of the member's tip, and the tool returns the push's id and the branch's new tip. Otherwise it is refused with a message that names the pushes on that branch the member has not fetched, records a read of them as every tool result that reports pushes does, and says to fetch, merge or rebase onto `origin/<branch>`, resolve any conflicts, commit and push again. A push of a tip the hub branch already has is reported as up to date, with no record, naming no push.

**How a push is checked.** Whatever a push brings is checked outside the hub's branches before it can move one:

- every object it brings passes git's strict object checks as its pack is indexed outside the hub's object store (`git index-pack --strict`), which check only the incoming objects and refuse a pack naming an object the hub lacks: well-formed objects and no reserved path such as `.git`. A pack that fails them never enters the store. They do not prove that every path can be checked out on a given filesystem (a name too long for it, say); such a failure is a transfer error to the fetching member, or the final write's `error`;
- its commits' trees hold no gitlink;
- its history reaches the task's history only through the base ([History](#history)), checked against `path`'s repository and not only the member's clone: since the hub holds every commit's history down to the base or a root, history from before the base arrives with a root commit that `path`'s repository holds;
- what it transfers fits the sandbox's file-read limit;
- the branch name is a hub branch name that can coexist with every hub branch ([The shared repository](#the-shared-repository)).

A push that fails a check is refused with a `ToolError` naming the check; nothing it brought becomes reachable from a hub branch. A push that passes becomes a bus record of kind `push`. The channel state holds every hub branch's tip as logical state, and its `admit()` and `apply()`, which the bus runs with no `await` between them, accept the push and commit its tip as the branch's new tip only if the branch is still at the tip the push was checked against, the push fast-forwards it, and its name still coexists with every hub branch. That commit is the only place a branch moves; git and filesystem work (the checks, the transfer, writing the hub's refs) happens outside it, and fetches, the final write and saving observe the committed tips. So:

- **No commit is reachable from a hub branch unless it passed the checks** (the base and seed aside, which the harness made).
- **Of two concurrent pushes to one branch, exactly one moves it**; the other is refused at admission and its member fetches. Of two concurrent pushes that create branches whose names cannot coexist, exactly one creates its branch.

**Guarantees, for every push and fetch:**

- **The hub only moves forward.** Every branch tip the hub ever had is an ancestor of the branch's later tips.
- **Attribution.** A push is the calling member's, bound by the runtime (`calling_member()`); commit authors inside it are recorded as claims.
- **Cancellation.** A cancelled push either moved its branch, and is recorded, or did not; a cancelled fetch leaves the clone usable, and the next fetch brings whatever it missed.
- **Failures reach the member, not the sample.** A transfer that fails (a sandbox command error or timeout, a transfer over the read limit) is a `ToolError` the member can act on; no git tool failure ends a member or the sample.

### Conflicts

Conflicts surface where git surfaces them, and members resolve them with git:

1. A push to a branch a peer moved is refused, naming the peer's pushes.
2. The member fetches and merges or rebases onto `origin/<branch>`. Edits to different parts of a file combine; overlapping edits, a file one side deleted and the other changed, and the other cases git reports, stop the merge with conflict markers or both versions in the working tree.
3. The member resolves them, commits and pushes again.

The harness never merges, never picks a side and never overwrites a peer's pushed work. A member can push a conflict marker or a broken build; that is its work, recorded as such. A member that never fetches has its pushes to a moving branch refused until it integrates.

### What members are told

The channel's paragraph in each member's preamble is a fixed template whose variables are the member's clone path and `branch`; the user docs own its exact text. It says:

- the clone's path, the member's own copy of the team's repository, where it works with the git CLI;
- that `origin` is reached only with `git_fetch` and `git_push`, and a CLI fetch, pull or push fails;
- that nothing moves between members until one pushes and another fetches, so it fetches before it starts and often after;
- that a push must fast-forward the shared branch: when refused, fetch, merge or rebase, resolve conflicts, commit and push again;
- that pushes are accepted only while the swarm runs, and refused once its stop begins, so it pushes finished work as it goes rather than at the end;
- that the team's result is `branch` on the shared repository when the swarm ends, and other branches may share work in progress;
- that build outputs and dependencies belong in `.gitignore`, since a push must fit the sandbox's transfer limit.

Under users isolation the member's working directory is its clone: the identity scope's `cwd` is the clone instead of the home, its user and `HOME` unchanged. Without isolation members start where the sandbox starts them, whose default the start keeps outside `path` ([Configuration](#configuration)); an agent given a working directory of its own (a bridged agent's `cwd`, an absolute `cwd` that overrides the identity scope's) starts there instead: the task author sets it to the member's clone, never `path`, and the start's check of the default does not validate it; copies of a counted member receive identical arguments, so members that need different explicit clone paths are separate member records, or omit the override where the identity scope supplies the clone, and the preamble's absolute path is how they find their clone; inspect_ai has no scope that sets only the working directory ([Not this design](#not-this-design)).

### Background work and nested loops

A member's nested loops, background subagents and the processes it leaves running share its clone. The channel's reach is `member`, so a subagent given `swarm_tools()` fetches and pushes as the member, and the evidence records which loop made each call. Nothing the swarm does changes the clone's working tree under them.

### Sandbox topologies

- **Shared sandbox.** Each clone is `/scratch/<member>/work`. Members are the default user, so a member can change a peer's clone or fetch from it by path: the channel keeps members apart by convention, as the `filesystem` channel does, and such transfers are not recorded.
- **Users isolation.** Each clone is `<home>/work`, made and used as the member's user, so with `peers="none"` only the member (and root) can change it. `path` belongs to the harness, which writes it as root at the end.
- **A sandbox per member.** Each clone is `path` in the member's own sandbox, so the member works where the image put the project. Sharing needs no volume. The default sandbox, whose `path` seeds the hub and receives the result, is a service of its own from the same image, used by no member; a default that is a member's (`x-default` on a member's service) is refused at the start, so `path`'s repository is only ever the task's and its `HEAD` never moves.
- **`local`.** Works without isolation, with `path` and the clones relative, under the sandbox's per-sample directory. Members' commands run on the host as the user that owns the hub, so a member can write the hub directly, bypassing its checks and the bus; `local` runs need trusted members.
- **Bridged members** run in any of these. Their CLI calls the tools through the bridge as the member; the evidence marks those calls `via="bridge"`.

### The end of the swarm

Once members have settled (every member that started has ended and, under users isolation, its reap has ended, whatever its outcome), and before the final step where there is one, `path` in the sample's default sandbox receives the team's change: the tip of `branch` wherever it differs from the seed. This happens whichever way a started run ends: normally, on an error, on a sample limit or on a cancellation, and the run's own ending is kept unless the write fails (below). A swarm whose start was refused or whose seeding failed has no result and performs no final write; it keeps its start error. The write is protected from cancellation for its whole duration, whether the cancellation came before it began or arrives while it runs, and is bounded only by a finite deadline of its own, since a provider's calls need not time out; a write cut short for any reason, its deadline included, has failed.

- **The write is files only.** It runs from a git directory the harness creates outside `path`, with `path` as its working tree, under the harness's configuration alone: no system, global or repository configuration of `path`, no hook, no fsmonitor, and no filter driver defined, so a `filter` attribute is inert. The result's own `.gitattributes` built-in conversions (`eol`, `working-tree-encoding`) apply as in any checkout with default configuration. Nothing in `path`'s `.git` is read as configuration or written: its index, `HEAD`, branches, tags, objects, configuration and history stay exactly as they were, and where `path` is not a repository the write makes none.
- **It touches only paths that differ between the seed and the result** (decision: Ransom, 2026-12-09). Afterwards each such path holds the result's file, or is gone where the result dropped it, whatever ignore rules match it, so a test file the team deleted is gone from disk; a write that leaves one of those paths out has failed. Nothing else in `path` is touched: files the team never changed keep the task's bytes, modes and timestamps, as a single agent leaves files it did not edit; ignore rules are never evaluated; an untracked file is removed only where a result file needs its place; and the task's virtualenv, build outputs and caches stay, as for a single agent that never ran `git clean`. The cost is that the write does not reassert unchanged files: one written directly in `path` during the run stays as written, which members cannot do under users isolation and can without it ([Security](#security)).
- **The scorer stages what is on disk.** `path`'s index is the task's, so a scorer's `git add -A; git diff --cached <start commit>` stages the team's files under `path`'s own settings, the same as a single agent's, and `git checkout <base commit> <files>` works unchanged. A decided limit: a new file a member commits where the ignore rules in `path` match (with `git add -f`) reaches `path`'s disk, so tests see it, but `path`'s index never lists it, so that patch leaves it out, as it would a single agent's ignored file; the push's record lists it and the hub holds the result commit (decision: Ransom, 2026-12-09).
- **The write replaces, never follows**, whatever entry is in its way below `path`. Under users isolation it runs as root, and the start applies isolation's own rule for homes and shares to `path` and every directory above it: each must be a real, root-owned directory not writable by group or others (created so where missing), so neither can be swapped for a link; a `path` under `/tmp` is refused.
- **Under users isolation, what the write keeps is the task's.** Everything the write does not touch (`path`'s `.git`, untracked files and tracked files the team did not change) is kept as it is, so the start also refuses a `path` containing any entry a member could write: everything below `path` must be root-owned and not writable by group or others, and carry no ACL, access or default (one recursive scan, refusing ACLs as isolation's preflight does for shares), so entries the write creates inherit no member access. Every file and directory the write creates is created member-unwritable, whatever creation mask the writer inherits. Members cannot change root's files, so this holds throughout the run, and a member process left by an unfinished reap cannot write what root owns or creates; an unfinished reap neither stops the write nor fails the sample. The write's own inputs in the default sandbox (the result's bundle, the scratch git directory) are created and kept where no member can write or redirect them.

In a shared sandbox without isolation, a sandbox process that outlives its call (a detached job, a command still running when its member was cancelled) can change `path` after the write, unrecorded; a task that needs a guaranteed scorer input uses users isolation.

**A final write that fails is the sample's error**, whichever way the run ended, so a `path` the write left part-way (a write can fail after changing some files, on a path the sandbox's filesystem cannot hold, say) is never scored as a successful sample. An evaluator that opts into scoring errored samples (Inspect's `score_on_error`) gets Inspect's documented partial-state behaviour: its scorer reads that `path`, and the sample keeps its error. Its error takes the place of a sample-limit or cancellation ending, which Inspect could otherwise score; an error that already ended the run stays the sample's error, with the write's failure noted on it. Saving the hub stays best effort ([Evidence](#evidence)).

`SwarmResultRecord` gains `git_seed_commit` and `git_result_commit`, both `None` without the channel. `git_result_commit` is the hub commit whose difference from the seed was applied to `path`; `path`'s repository does not hold it. It is `None` when the write failed, which the `git_final` event explains.

### Evidence

- **Pushes** are records of the `git` channel, with ids `g-<n>`. A push's `sent` and `delivered` evidence carry, as the record's operation data: the branch, its old and new tips, the commits it put on the branch (id, claimed author and timestamp; the same range as its push record, [The shared repository](#the-shared-repository); the list is bounded, with its full count, and the full range can be read from the saved hub), and each file it changed on the branch (path, change kind, size and blob hash) against the branch's old tip, or against the empty tree for a new branch, so a push that creates a branch lists every file its tip tracks; no content; the record's payload is empty. Refusals at `admit()` (the branch moved, not a fast-forward, a conflicting name) are `sent` events with the refusal; refusals by the checks are the tool call's error.
- **Fetches** are `read` events of the pushes each brought, with those pushes as `depends_on`.
- **`git_seed`**, a `SwarmEvent` with no member, carries the base and seed commits and each member's clone path; **`git_final`** carries the result commit, the final write's outcome (`ok`, or `error` with its message) and the saved repository's outcome.
- **Pushed commits are saved with the sample.** After the final write, whichever way the swarm ends, a per-sample part of the `.eval` log holds every pushed commit, every hub branch and the push records ([The shared repository](#the-shared-repository)), through the inspect_ai API for binary sample parts this design assumes; its format is the saving step's choice, as long as it restores every hub branch at its tip (branches still at the base or seed included), every push record and every pushed commit, including when nothing was pushed; a plain bundle of the commits after the base does not (it leaves out branches at the base and cannot be empty), so the step picks a representation that does. A `.json` log gets none (`unsupported` in `git_final`); a failure to save is recorded and does not fail the sample. The channel ships without the saved hub and gains it once inspect_ai has that API (decision: Ransom, 2026-12-08); until then a sample records each push's commits, files and blob hashes and the result is in `path`, but the content of pushes not in the result is lost with the sandbox.
- **Metrics.** The existing per-channel communication metrics count each member's committed pushes (records) and its recorded reads, one per read event: each fetch's read of the pushes it brought, and each push refusal's read of the peers' pushes it reports. Reads are observations, not a count of fetch calls. A push's payload is empty, so pushes add nothing to `record_bytes`, which counts text payload bytes; the size of what a push changed is in its file list. The channel adds no metric fields.

Paths, branch names and commit metadata are JSON strings in event data, never rendered as Markdown, with invalid UTF-8 escaped; a push's file list is bounded, with its full count. The user docs own the field list, and [swarm-event-types.md](swarm-event-types.md) gains `git_seed` and `git_final`.

**Attribution.** Who: the member that pushed, from the runtime, on the bus and in the saved hub's push record; commit authors are the member's claims. What: every file change in the pushed commits, with content in the saved hub. When: the push, and the commits' own timestamps. Not recorded: work never pushed, states between commits, history rewritten before pushing, transfers between clones outside the tools, and local file reads from clones.

## Alternatives considered

**The git-backed filesystem** (`swarm-git-filesystem.md`). Both keep a hub in the host, check what members send before it enters, move commits through the provider's calls, refuse a default sandbox that is a member's own, and end with the same kind of final write: only the paths the team changed from the seed, from a git directory of the harness's own, with the task's `.git` and build outputs kept, so a repository scorer runs in `path` under either. They differ in who moves changes and who resolves conflicts:

| | Git-backed filesystem | Git channel |
|---|---|---|
| Sharing | automatic, at every turn boundary of the member's own loop, on `sync_files`, and at its end | only when a member calls `git_push`; peers' work arrives only on `git_fetch` |
| Conflicts | resolved by the harness, line by line, the version synced last winning, every overwrite recorded | refused at push; resolved by the member with git, nothing overwritten |
| What members see | plain files; no git workflow, and no task history except the image's `.git` in a member's own sandbox; told about syncing or only that files change | a git clone, with the task's history where `path` is a repository; told to use git |
| Writes under a member mid-turn | an update can overwrite a background write | never: the harness writes a clone only when making it |
| What is recorded | every change in the checkout at each sync, pushed or not | only pushed commits, with the pushing member in the saved hub's push records |
| Final write's conversions | files byte for byte (attributes overridden) | the result's built-in conversions applied |
| Members' working directory | their checkout, in every topology | their clone under users isolation; otherwise the sandbox's own |
| Bridged members | refused (no turn boundaries) | supported |
| Runtime hooks | swarm start, each member's start, every turn boundary of its own loop, the end of a hold, each member's end, swarm end | swarm start and swarm end |
| inspect_ai additions | binary sample parts; a working-directory scope without a user | binary sample parts |
| Depends on members | nothing: syncing works whatever members do | members fetching, integrating and pushing; work not pushed is lost |

The git-backed filesystem suits arms where file sharing must not depend on members' git discipline, or where every change must be attributed, pushed or not; the git channel suits arms that study agents collaborating through version control, with the task's history in their clones, and bridged members. Each design stands alone; if both are built, they can share the hub, its intake checks, the transfers and most of the final write, while seeding, the saved format and the final write's handling of conversions differ.

**Making `path` exactly the result, with no `.git`.** Rejected, here as in the git-backed filesystem: repository tasks need their scorers to run unchanged in `path`'s own repository. The cost is that everything in `path` the final write does not touch (its `.git`, untracked files, and tracked files the team did not change; [The end of the swarm](#the-end-of-the-swarm)) is trusted only as far as the topology keeps members out of it.

**Ordinary git in `path`'s own repository** for the final write, making its index the result's tree. It would put a file a member force-added past `.gitignore` in the scorer's patch, but `path`'s configuration would then apply to the write: conversion rules, filter drivers, included configuration files and sharing settings (which can recreate the index writable by members) each would need a refusal or an ownership rule, since ordinary git makes the task's configuration and metadata part of the final write. **The result's tracked set in `path`'s index**, set from the harness's own git directory, has the same cost: writing `path`'s index or object store makes its `.git` part of the write again, while the scorer rebuilds the index from disk with `git add -A` anyway. Both rejected for the files-only write, accepting the force-added-file limit (decision: Ransom, 2026-12-09). **Skipping the final write after an unfinished reap.** Rejected: under users isolation a surviving process cannot write `path`, and a skipped write would let the sample be scored against the seed (decision: Ransom, 2026-12-08).

**Promising the scorer exactly the pushed blobs.** Rejected: it is stronger than a single agent's staging, which follows `path`'s settings, as the scorer's does (decision: Ransom, 2026-12-08). **Removing untracked files the result's ignore rules do not match** at the final write. Rejected: it would delete task inputs (a virtualenv) whenever a `.gitignore` change exposed them, and would depend on which ignore rules apply (decision: Ransom, 2026-12-08).

**Letting the default sandbox be a member's own.** Rejected: `path` would be that member's live clone, so its `HEAD` would move, the final write would meet whatever state the member left (a branch of its own, a half-finished rebase), and the member's unpushed files would reach a scorer that stages untracked files. One more container per sample costs less (decision: Ransom, 2026-12-08).

**Sharing only `branch`, or leaving users isolation for later.** Rejected: feature branches are part of the workflow the channel studies, and the channel is designed complete beside the git-backed filesystem (decision: Ransom, 2026-12-08).

**CLI-only, with a remote in the sandbox.** A bare repository in a shared sandbox gives members `git push` for free, but members can rewrite it, nothing says who pushed, and per-member sandboxes cannot reach it. A git server in a service container needs network between sandboxes and attributes pushes only by address. A remote helper tunnelling to the host needs a helper program in every image and a second transport. Rejected: each loses attribution or the intake, or costs image changes.

**Tools for every git operation** (`git_commit`, `git_merge`). Works for members without a shell. Rejected: it reimplements git's interface, which agents already know, and conflict resolution is still editing files.

**A `git_pull` tool that also merges.** Rejected: the harness would change the member's working tree mid-turn, under its running processes, and would pick merge over rebase for it.

**Sending the task's whole history to the hub.** Rejected: histories exceed the sandbox's read limit, and the sandboxes already hold them.

**A history-free seed** (a root commit holding `path`'s files, as the git-backed filesystem seeds). This would also work, since the scorer never reads the hub's history, and would remove the shallow hub and the pre-base refusal. Rejected because members would lose the task's history (`git log`, `git blame`, `git diff <task commit>`), and in per-member sandboxes the whole seed, tens of megabytes for a large repository, would be written into every sandbox with a `main` unrelated to the image's history.

**Force pushes and branch deletion.** Rejected: either would let one member discard a peer's pushed work and the record of it.

**Pushes outside the bus.** Rejected: the bus gives a push its sender binding, evidence and critical-path links, and `admit()` with `apply()` is exactly the fast-forward compare-and-swap.

**Telling members about new pushes unprompted.** Rejected for now: the swarm adds nothing to a member's conversation for the shared memory either (decision: Ransom, 2026-10-27) ([Not this design](#not-this-design)).

## Compatibility and migration

- **inspect_swarm.** A new channel, `git()`, exported, and `"git"` accepted by `swarm_bridged_tools()`; nothing changes for swarms without it. New `SwarmResultRecord` fields default to `None`, so earlier records load.
- **Eval logs.** New communication records of channel `git` and `SwarmEvent` kinds `git_seed` and `git_final`, needing no schema or viewer change; `.eval` logs gain a per-sample part holding the pushed commits and the hub's push records.
- **inspect_ai.** Saving the hub needs an inspect_ai API for a binary part attached to a sample; nothing else in the channel needs anything new from inspect_ai.
- **Tasks and images.** The swarm's host runs Linux or macOS (Windows through WSL). Every sandbox the channel uses needs `git`, as does the host, no older than the minimum the user docs name. At the end `path` holds the result's files wherever the team changed the seed, and any `.git` there is untouched, so a scorer of a repository task stages the team's change itself, as for a single agent; a file a member force-added past the ignore rules is on disk but not in a `git add -A` patch ([The end of the swarm](#the-end-of-the-swarm)). In per-member sandboxes, the default sandbox is a service no member uses, and a repository at `path` must hold the seed's base, which an image built from the same commit does. Under users isolation the default sandbox's default user is root, `path`, the directories above it and everything below it must be owned by root and not writable by group or others, and members must be able to read `path`'s repository. In a shared sandbox, environments built against `path` do not see members' clones ([Members' clones](#members-clones)). Submodules are refused, and changing filtered files (Git LFS) is not supported: they cross as their pointers ([History](#history)). A scorer the task runs during the swarm, inside an attempt loop (`react(attempts=...)`) in a shared sandbox, sees `path` before the final write (the seed, not a member's clone or the hub's result) and may change it, as SWE-bench's stages files and resets test files; such tasks check a member's clone instead, or do without in-loop scoring.
- **Providers.** Docker and `local`. On inspect_k8s_sandbox file calls take no user, so under users isolation member-side transfers must go through exec; the implementation settles which calls it uses, and the start refuses a provider it cannot drive.

## Security

**Untrusted input that reaches the new code**, all written by members, whose tools run model output:

- **What a push transfers.** The member controls its clone and its git, so a transfer can be crafted. Nothing it brings is reachable from a hub branch until it passes the checks of [The tools](#the-tools), with the harness's configuration; git's strict checks refuse malformed objects and paths a checkout cannot hold, such as `.git` in any case. The hub never checks anything out on the host. Bounding the resources a crafted pack uses (memory, disk, time) is the implementation's.
- **Branch names**, which reach peers' tool results and the evidence: hub branch names, from a small ASCII set, of bounded length. Tool results otherwise show only push ids, member names and abbreviated commit ids, never file names, commit messages or content.
- **A clone's configuration and hooks.** The tools run git in a clone only as its member, during its tool call, so a hook it planted runs with its own rights. The hub and the harness's own git directories are never configured from members' content or from `path`. The final write reads none of `path`'s configuration and runs no hook, fsmonitor or filter; it writes only files below `path` that the seed or result tracks, never `path`'s `.git`, and under users isolation its own inputs are beyond members' reach ([The end of the swarm](#the-end-of-the-swarm)).
- **`.gitattributes` and `.gitignore` in the tree.** In members' clones they act as git makes them act. At the final write filter attributes are inert, since it defines no driver, and the built-in conversions they ask for apply as in any checkout; the write never evaluates ignore rules.
- **Tree content checked out by peers.** A symbolic link or executable a peer pushed is checked out by a member that merges it, and a file a peer pushed (a test, a build script) runs in the identity of the member that runs it, as with any shared repository ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)). A scorer that follows a symbolic link in `path` follows what members pushed.

**What it does not guarantee.** In the `local` sandbox the hub is within members' reach. In a shared sandbox without isolation, members can change each other's clones and exchange commits outside the tools, and can write files directly into `path` during the run; a file written there stays through the final write wherever the team's change does not touch its path (an untracked file, or a tracked one the team left unchanged), and a scorer that stages files (`git add -A`) includes it, unrecorded. Without isolation, a sandbox process that outlives its call can change `path` after the final write. Under isolation, reaping's own limit applies ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).

## Test environment

The hub, the tools, seeding, clones and the final write are tested without Docker, with the `local` sandbox and `git` on the host, which the CI runners have. Tests that need Docker (users isolation's identities and the root final write, per-member sandboxes, an image's repository) are marked `slow` and skipped in CI, as the existing Docker tests are; no new job and no secret. No test needs a model provider.

## Implementation plan

1. **The hub and transfers.** Host and sandbox git checks, seeding (base, seed and the shallow hub), clones per topology, fetch and push as branch updates with or without a transfer, push intake with its checks (pre-base ancestry and branch-name coexistence included), and the files-only final write into `path` from a scratch git directory under its deadline, driving the `local` sandbox. Files: `src/inspect_swarm/_git.py`, `tests/test_git_channel.py`.
2. **The channel and the runtime.** `git()` and its refusals, the channel state with `push` records and its admission, the two tools with their reads, the preamble, seeding and clones after isolation's setup, the identity scope's `cwd` under isolation, the final write once members settle however the run ends, its failure as the sample's error, the events and the record fields. Files: `src/inspect_swarm/_channel/git.py`, `src/inspect_swarm/_swarm.py`, `src/inspect_swarm/_controller/_control.py`, `src/inspect_swarm/_isolation.py`, `src/inspect_swarm/_evidence.py`, `src/inspect_swarm/_record.py`, `src/inspect_swarm/__init__.py`, tests.
3. **Bridged members.** `"git"` in `swarm_bridged_tools()`'s table and accepted beside bridged members by `_check_bus_channels()`. Files: `src/inspect_swarm/_bus/_bridged.py`, `src/inspect_swarm/_swarm.py`, tests.
4. **Topologies under Docker.** Users isolation, per-member sandboxes beside a default service of their own and a SWE-bench-shaped seed, with slow tests and a compose file under `tests/git_channel/`. Files: `tests/test_git_channel_docker.py`.
5. **The saved hub.** Every pushed commit and the push records, written from the bus's push records just before saving, in a per-sample part of `.eval` logs, in the format this step chooses, and `git_final`'s outcome for it, once inspect_ai has the binary per-sample part API. Steps 1 to 4 ship without it (decision: Ransom, 2026-12-08). Files: `src/inspect_swarm/_git.py`, tests.
6. **Docs and an example.** A `docs/git.qmd` page (including what bypasses the channel: direct writes into `path` or a peer's clone without isolation), the channel in `docs/channels.qmd`'s list, topology notes in `docs/sandboxes.qmd` and `docs/isolation.qmd`, the new kinds in [swarm-event-types.md](swarm-event-types.md), and `examples/git_channel.py`: three `bash()` members fixing a small repository in a shared sandbox.

## Open questions

None.

## Not this design

- **`swarm_wait` on pushes**, so a member can wait for a branch to move instead of fetching to check.
- **Notices of unfetched pushes** in a member's conversation or in every git tool's result.
- **A working directory for members without isolation**: once inspect_ai has a scope that sets only the working directory (which the git-backed filesystem design also needs), members would start in their clones in every topology.
- **Submodules and tags** in the shared repository.
- **Per-member branch permissions** (a member may push only its own branches, or only a lead may push `branch`).
- **A `describe` argument** varying what members are told about git, as a treatment.
- **Recording transfers between clones outside the tools** in a shared sandbox without isolation.
- **A cap on the saved hub's size.**
- **In-loop verification of an artifact** ("stop when the tests pass"): a verifier reading `branch`'s tip during the run.
