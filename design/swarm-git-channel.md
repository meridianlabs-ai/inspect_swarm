# Inspect Swarm: a git channel

## Overview

With `channels=[git()]`, every member of a swarm works in a git repository of its own, a clone of one shared repository that the swarm keeps outside every sandbox. Nothing moves between members on its own. A member uses the git CLI in its sandbox for everything local (commit, branch, diff, log, merge, rebase, resolving conflicts) and two channel tools for the only operations that cross to the shared repository: `git_fetch` brings every branch of the shared repository into its clone as `origin/<branch>`, and `git_push` sends one of its branches there. A push must fast-forward the shared branch; when a peer has pushed first, the push is refused, and the member fetches, merges or rebases with git as any engineer would, resolves the conflicts git reports, and pushes again. The harness never merges and never writes a member's working tree after creating it.

The shared repository starts from the task's directory (`path`, `/workspace` by default), keeping the commit ids of the task's own repository, and when every member has ended, `path` is made the tip of the team's branch (`main` by default), so a scorer reads the team's pushed work there with the task's own git history intact. Every push is a record on the swarm's bus, attributed to the member that made it and listing the commits and files it brought; every fetch is a read of the pushes it delivered, so the swarm's critical path links them. The same mechanism serves a shared sandbox, users isolation, per-member sandboxes and bridged members.

## Why

Ransom asked for a git channel alongside the git-backed filesystem design (`swarm-git-filesystem.md`): "This would not sync automatically like the existing design. Instead the agents would have tools (or just use a CLI) to perform git actions." (decision: Ransom, 2026-12-08)

- **Members that collaborate the way coding agents are trained to.** Claude Code, Codex and native agents with a shell already use branches, commits, merges and conflict resolution. A channel in which sharing is a deliberate push, and integrating is a deliberate fetch and merge, tests whether agents coordinate well with the workflow human teams use, which the git-backed filesystem's automatic, harness-resolved sync deliberately hides from them.
- **Who changed which file, when, and what** ([Channels: shared files are observed, not recorded](../docs/channels.qmd#shared-files-are-observed-not-recorded)). Every change that reaches a peer or the scorer here arrives through a push that names its member, its commits and its files, whatever made the change (a tool call, a redirect, a script), in every topology.
- **Bridged members.** The git-backed filesystem syncs at turn boundaries, which a bridged CLI does not have, so it refuses bridged members. A channel whose sharing is a tool call needs no boundaries.

## Goals and non-goals

Goals:

- A `@swarm_channel` factory, `git()`, with plain-value configuration, that gives each member a clone of one shared repository and the tools to fetch from and push to it.
- Conflicts surfaced and resolved by members with git's own mechanisms; the shared repository's branches only move forward.
- Members that keep the task repository's commit ids and history, so diffs against the task's commits work in members' clones and in the scorer's `path`.
- One mechanism for the shared sandbox, users isolation, per-member sandboxes and bridged members.
- Evidence of every push and fetch through the swarm's bus, and the shared repository saved with the sample.

Non-goals:

- **Automatic syncing** of any kind: the git-backed filesystem design's job.
- **Recording work that is never pushed.** Changes a member keeps in its own clone reach no one and are not recorded.
- **Tools for local git operations.** Committing, merging and resolving conflicts are the CLI's.
- **Containment**, which the topology decides ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).
- **Changing the `filesystem` channel**, which stays the default.
- **Designing inspect_ai's per-sample log parts.** Saving the shared repository assumes inspect_ai can store a binary part with a sample in an `.eval` log, as the git-backed filesystem design does.

## Current behaviour

### Channels, the bus and the runtime

- `Channel` holds configuration, checks the roster, opens per-run state and gives each member preamble text (`src/inspect_swarm/_channel/_channel.py`). A channel with records sets `name` and `prefix`; its tools hand the bus a `Draft`, and the bus calls the state's `validate()`, `admit()` and `apply()` with no `await` between them, writing `sent` evidence for accepted sends and `admit()` refusals and `delivered` evidence for applied records (`SwarmBus.deliver()` in `src/inspect_swarm/_bus/_bus.py`). A tool whose result depends on records reports them with `bus.read(name, records, depends_on=...)`, which the critical path links (`ChannelRun.bus`).
- `reach="member"` gives a channel's tools to nested loops a member gives `swarm_tools()` (`Channel.reach`).
- Communication metrics are counted per member and per channel with records from that evidence (`_comm_metrics()` in `src/inspect_swarm/_metrics.py`), so a new channel with records gets record and read counts with no new fields.
- `filesystem()` is an instructions-only channel (`src/inspect_swarm/_channel/filesystem.py`).
- No channel has a hook when the swarm starts or ends. The runtime has such points for users isolation: `setup_isolation()` runs before the controller starts (`execute()` in `src/inspect_swarm/_swarm.py`), with the time cap derived after it, and the census runs once every member has ended and been reaped (`_census()` in `src/inspect_swarm/_controller/_control.py`).
- Under users isolation each member runs inside `member_identity()` (`src/inspect_swarm/_isolation.py`), which enters inspect_ai's `sandbox_identity(user, cwd=home, sandbox=...)`: built-in tools and custom tools' sandbox calls that name no user run as the member, starting in its home. Without isolation members run as the sandbox's default user, starting in the sandbox's working directory.
- Bridged members get channel tools only through `swarm_bridged_tools()` (`src/inspect_swarm/_bus/_bridged.py`), which serves `messages` and `shared_memory` from a table of tool declarations per channel; `swarm()` refuses a bridged member beside any other channel with records (`_check_bus_channels()` in `_swarm.py`).
- A member that chooses its own name is accepted only beside the `filesystem` channel or none (`_check_chosen_names()` in `_swarm.py`), so it is already refused beside this one.
- A result contract's verifier checks submissions while the swarm runs (`_take_verdict()` in `_controller/_control.py`).
- Inspect's sandbox limits cap a file read from a sandbox at 100 MiB and a command's output at 10 MiB by default (`inspect_ai.util._sandbox.limits`).
- The `local` sandbox resolves a relative path under its per-sample temporary directory (`LocalSandboxEnvironment`).

### Who would use it

No task in this repository or the satellite checkouts (inspect_evals, inspect_swe, inspect_flow, inspect_scout) builds a swarm. The examples use a shared sandbox with the `filesystem` channel (`examples/shared_sandbox.py`) and per-member sandboxes with a `/workspace` volume (`examples/proof_swarm.py`). The obvious first users of a git channel are repository tasks in the shape of inspect_evals' SWE-bench: the sandbox holds the project at `/testbed` as a git repository whose `HEAD` is the official image's setup commit on top of the instance's base commit, and the scorer runs `git add -A; git diff --cached <start commit>` there and `git checkout <base commit> <test files>` before running tests (`swe_bench_scorer()` and `get_eval_script()` in `src/inspect_evals/swe_bench/scorers.py`). Such a scorer needs `path`'s own repository, with the task's history, and the team's change in its working tree. Those repositories' histories are hundreds of megabytes, over the sandbox's read limit.

### Git *(spike)*

Checked with git 2.43 on the host, in throwaway scripts:

- A bare repository can hold a commit without its ancestors: a pack of the commit and its whole tree, indexed into the repository, with the commit listed in its `shallow` file, passes `git fsck --strict`.
- A bundle made from such a shallow repository claims a complete history, and cloning from it fails ("Failed to traverse parents"); so a shallow history cannot be sent as a bundle.
- A bundle whose prerequisite is that boundary commit works both ways: a member's push (`git bundle create <file> main --not <boundary>`) is checked and unbundled into a quarantine object store beside the shallow repository, and the repository's later commits fetch into a clone that holds the boundary. After two clones changed the same line, `git merge origin/main` reports the conflict and leaves markers, as in any clone.
- A remote whose URL is a path that does not exist makes `git push` and `git fetch` fail at once with git's own error naming that path ("'<path>' does not appear to be a git repository"), without touching the network.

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

The sandbox has `git`, and the task's project is at `/testbed`. Each member works in its own clone (`/scratch/<member>/work` in a shared sandbox) with the git CLI, calls `git_fetch` and `git_push` to share, and is told that the team's result is `main` on the shared repository. When every member has ended, `/testbed`'s working tree is the tip of `main`, its own `.git` untouched, and the scorer diffs it against the task's commits as it would a single agent's work. Members run to their end (`stop="end"`), as for any task scored on a shared artifact; under a stop that cancels members, work not yet pushed is not in the result.

### Configuration

```python
# src/inspect_swarm/_channel/git.py
@swarm_channel
def git(
    path: str = "/workspace",
    branch: str = "main",
    max_file_size: int = 10 * 1024**2,
) -> Channel:
    ...
```

- **`path`**: a normalised directory in the sample's default sandbox, which seeds the shared repository when the swarm starts and receives the team's result when it ends ([The end of the swarm](#the-end-of-the-swarm)). A relative one resolves against the sandbox's working directory, as Inspect's sandbox calls resolve it; in the `local` sandbox it must be relative and resolve, symbolic links included, inside the per-sample directory.
- **`branch`**: the shared branch whose tip is the team's result, and the branch each member's clone starts on. A valid git branch name.
- **`max_file_size`**: a push that adds or changes a file larger than this is refused, naming the file.

The arguments are plain values, so arms that differ in any are distinct in an eval set. The channel has `name="git"`, `prefix="g"` and `reach="member"`.

`git()` and `swarm()` refuse at construction, with `ValueError` naming the argument:

- a `path` that is not normalised, or a `branch` that is not a valid branch name;
- the channel beside the `filesystem` channel, since both tell members where their working files are;
- the channel beside an `artifact_result()` with a verifier, which would check `path` during the run, when it holds only the seed;
- a member named `.` or `..`, whose clone would not be a directory of its own, and a member whose name git cannot use in a commit identity (containing `<`, `>` or a newline). Members that choose their own names are refused already.

The swarm refuses when it starts, with `RuntimeError` naming the sandbox or path: no `git` on the host or in a sandbox the channel uses, or one older than 2.25; a `path` that exists and is not a directory; a `path` inside a git repository but not its top level; a seed whose tree holds a gitlink (submodules are not supported); a member sandbox whose repository at `path` lacks the base commit ([History](#history)); under users isolation, a member that cannot read `path`'s repository, and a `path` that is, or lies below, a directory members could write or redirect ([The end of the swarm](#the-end-of-the-swarm)); in a shared sandbox, a resolved `path` that is, contains or lies inside the clones' tree or a `rw` share; and in the `local` sandbox, a `path` that is absolute or resolves outside the sample's directory.

### Tools or CLI

Members use **both**, split where git itself splits: every git operation that does not reach another repository (all but `fetch`, `pull`, `push` and their kin) is local and needs nothing from the swarm, so members run it with the git CLI through whatever shell tool they have; the two operations that cross to another repository are channel tools.

- The shared repository is in the swarm's host process, which no sandbox can reach; every way to give the CLI a remote loses attribution or the intake checks, or needs network or a helper in every image ([Alternatives considered](#alternatives-considered)).
- As tools, a push is attributed by the runtime to the calling member, checked before any peer can fetch it, carried through the bus with its evidence, and visible to sentinel's tool stages, in every topology, with nothing in the image but `git`.

Each clone's `origin` remote has a URL that is a path that does not exist and whose name tells the member to use the tools, so a CLI `git fetch`, `git pull` or `git push` fails at once with that path in git's error. `git()` needs members that can run commands in their sandbox; a member without a shell tool can fetch but has nothing to commit.

### The shared repository

The shared repository, the *hub*, is a bare git repository in a temporary directory of the swarm's host process, one per swarm run, owned by the harness and removed when the run ends, after it is saved ([Evidence](#evidence)). Its configuration and hooks are the harness's, and git reads no attributes, hooks or configuration from its content. Members reach it only through the tools, in every sandboxed topology; in the `local` sandbox members' commands run on the host as the user that owns it ([Sandbox topologies](#sandbox-topologies)). Commits move between the hub and sandboxes as git bundles and packs that sandbox commands produce and apply, through the provider's exec and file calls, each bounded by Inspect's sandbox limits.

The hub holds branches only. A branch is created by a member's first push to it and moves only forward: a push that is not a fast-forward of the branch's current tip is refused, and no tool deletes a branch or pushes a tag. So everything ever pushed stays in the hub's history.

### History

When the swarm starts, before the controller and after users isolation's setup, the swarm seeds the hub from `path` in the sample's default sandbox:

- When `path` is the top level of a git repository with a commit checked out, that commit is the **base**. The **seed** is the base when the working tree matches it, and otherwise one commit on the base holding the working tree as `git add -A` would stage it (ignore rules honoured), authored by the swarm.
- Otherwise there is no base, and the seed is a root commit holding `path`'s files as `git add -A` would stage them in a new repository; an absent `path` seeds an empty tree.

The seed is `branch`'s first tip. With a base, the hub holds the seed and the base, each with its whole tree, but none of the base's ancestors: it is shallow at the base. Every repository in a sandbox (each member's clone and the harness's own repository in the default sandbox) then already holds the base and its history, made inside that sandbox, so transfers between the hub and a sandbox carry only commits after the base. Without a base the hub's history starts at the seed, and a repository that lacks the seed receives it whole. A task repository's history never crosses to the host, whatever its size, and commit ids are the task's own: a member's `git log` and `git blame` reach the task's history, and a scorer's base commit is an ancestor of the team's result. The spike above shows the shallow hub and the base-prerequisite bundles work; the one thing that cannot cross is a shallow history, which this layout never sends.

Seeding runs as the sandbox's default user in `path`'s repository, whose content and configuration are the task's, before any member starts. As with isolation's setup, the swarm's time cap is derived after seeding and the clones are made, so neither counts against it.

### Members' clones

Each member's clone is at a fixed place per topology ([Sandbox topologies](#sandbox-topologies)) and is made for every member when the swarm starts, after seeding, before the controller starts:

- In a shared sandbox it is a local clone of `path`'s repository (sharing or copying its objects, inside the sandbox), made as the member's user under isolation.
- In a member's own sandbox it is the repository already at `path`, which must hold the base when there is one; without a base, where `path` is not a repository there, a new one is made there.
- Every clone then receives the hub's commits after the base, has `origin/<branch>` and a local `branch` at the seed, checked out with tracked files forced to the seed's (untracked and ignored files are left as git leaves them), and has a committer identity naming the member.

A member that starts later than others (one a controller wakes on demand) starts at the seed, not at its peers' latest work, and its first `git_fetch` brings the rest: with no automatic sync, a clone is as fresh as its last fetch at every moment, and the preamble says so.

The harness writes a member's working tree only when it makes the clone (and, where the clone is `path` in the default sandbox, at the final write after the member has ended). In between, nothing but the member changes its files, branches or index: `git_fetch` changes only `origin/*` and the object store. A clone's configuration and hooks are the member's, and the tools run git in it only as the member, during the member's own tool calls.

In a shared sandbox the clone is not `path`, so an environment the task built against `path` (an editable install, a virtualenv) does not see members' changes, and ignored files in `path` (build artefacts) are not in the clone. Tasks in a shared sandbox build their environment inside each clone or install from the working directory; the user docs say so. In a member's own sandbox the clone is `path`, so the image's environment applies to it.

### The tools

Both tools come with the channel through `swarm_tools()` and, for bridged members, `swarm_bridged_tools(["git"])`. A member's git tool calls run one at a time, whichever of its loops makes them; calls of different members run concurrently.

**`git_fetch()`** takes no arguments. It brings every hub branch into the calling member's clone as `origin/<branch>`, with the objects they need, and returns one line per branch that moved since the member's last fetch: the branch, its old and new tips (abbreviated) and the pushes that moved it, by id and member (`main: 3f2a91c..8be0d47 (g-4 alice, g-7 bob)`). It never shows file names or content; the member reads those with git. Its result reports every push it brought with `bus.read("git", ...)`, so the member's later work depends on them in the critical path. A fetch into a clone that lacks what an incremental transfer needs receives every commit after the base; a clone that no longer holds the base cannot fetch or push, and both tools say so.

**`git_push(branch: str | None = None)`** sends the member's local `branch` (by default the branch checked out in its clone) to the hub's branch of the same name. The push succeeds when the hub branch does not exist yet or its tip is an ancestor of the member's tip, and the tool returns the push's id and the branch's new tip. Otherwise it is refused with a message that names the pushes on that branch the member has not fetched and says to fetch, merge or rebase onto `origin/<branch>`, resolve any conflicts, commit and push again. A push that would leave the hub branch where it is is reported as up to date, with no record.

**How a push is integrated.** The tool makes a bundle of the branch in the member's clone, excluding the hub commits the clone holds, as the member; the host reads it and fetches it into a quarantine object store beside the hub, and the push is checked there:

- every object it brings passes git's strict object checks (`git fsck --strict`), which also refuse paths a checkout cannot hold, such as `.git`;
- its commits' trees hold no gitlink;
- no file it adds or changes is larger than `max_file_size`, read from object headers;
- the bundle fits the sandbox's file-read limit, and the branch name is a valid branch name of at most 200 bytes.

A push that fails a check is refused with a `ToolError` naming the check and, for a size, the file; nothing of it enters the hub. A push that passes has its objects promoted into the hub, then becomes a bus record: a `Draft` of kind `push` naming the branch, the tip it was checked against and whether it fast-forwards that tip. The state's `admit()` refuses it when the branch has moved since that check or the push does not fast-forward, and `apply()` moves the branch. Because the bus runs `admit()` and `apply()` with no `await` between them, the branch's move is a compare-and-swap: of two concurrent pushes to one branch, the second is refused and its member fetches. Refusals at `admit()` are in the record's `sent` evidence; objects of a refused push stay unreferenced in the hub and are not saved.

**Guarantees, for every push and fetch:**

- **The hub only moves forward.** Every branch tip the hub ever had is an ancestor of the branch's later tips, and every commit that reaches it passed the checks above.
- **Attribution.** A push is the calling member's, bound by the runtime (`calling_member()`), never taken from model output; commit authors inside it are whatever the member's git wrote and are recorded as claims.
- **Cancellation.** A cancelled push either moved its branch, and is recorded, or did not; a cancelled fetch leaves the clone usable, and the next fetch brings whatever it missed.
- **Failures reach the member, not the sample.** A transfer that fails (a sandbox command error or timeout, a bundle over the read limit) is a `ToolError` the member can act on; no git tool failure ends a member or the sample.
- **Time.** A tool's time counts as the member's, as any tool call's does.

### Conflicts

Conflicts surface where git surfaces them, and members resolve them with git:

1. A push to a branch a peer moved is refused, naming the peer's pushes.
2. The member fetches and merges or rebases onto `origin/<branch>`. Edits to different parts of a file combine; overlapping edits, a file one side deleted and the other changed, and the other cases git reports, stop the merge with conflict markers or both versions in the working tree.
3. The member resolves them, commits and pushes again.

The harness never merges, never picks a side and never overwrites a peer's pushed work. A member can commit a conflict marker or a broken build and push it; that is the member's work, recorded as such. A member that never fetches works on a stale base, and its pushes to a moving branch are refused until it integrates.

### What members are told

The channel's paragraph in each member's preamble is a fixed template whose variables are the member's clone path, `branch` and `max_file_size`; the user docs own its exact text. It says:

- the clone's path, which is the member's own copy of the team's repository, and that the member works there with the git CLI;
- that `origin` is the team's shared repository, reached only with `git_fetch` and `git_push`, and that a CLI `git fetch`, `git pull` or `git push` fails;
- that nothing the member does reaches the others until it pushes, and nothing of theirs reaches it until it fetches, so it fetches before it starts and often after;
- that a push must fast-forward the shared branch: when refused, fetch, merge or rebase onto `origin/<branch>`, resolve conflicts, commit and push again;
- that the team's result is `branch` on the shared repository when the swarm ends, and work not pushed there is not part of it; other branches may be pushed to share work in progress;
- that files over `max_file_size` cannot be pushed, so build outputs and dependencies belong in `.gitignore`.

Under users isolation the member's working directory is its clone: the identity scope's `cwd` is the clone instead of the home, its user and `HOME` unchanged. Without isolation members start where the sandbox starts them, and the preamble's absolute path is how they find their clone; inspect_ai has no scope that sets only the working directory ([Not this design](#not-this-design)).

### Background work and nested loops

A member's nested loops, background subagents and the processes it leaves running share its clone. The channel's reach is `member`, so a subagent given `swarm_tools()` fetches and pushes as the member, and the evidence records which loop made each call. Nothing the swarm does changes the clone's working tree under them.

### Sandbox topologies

- **Shared sandbox.** Each clone is `/scratch/<member>/work`. Members are the default user, so a member can read and write a peer's clone, and can fetch from it or push into it with the CLI by path: the channel keeps members apart by convention, as the `filesystem` channel does, and such transfers are neither prevented nor recorded.
- **Users isolation.** Each clone is `<home>/work`, made and used as the member's user, so with `peers="none"` only the member (and root) can change it. `path` belongs to the harness, which writes it as root at the end.
- **A sandbox per member.** Each clone is `path` in the member's own sandbox, so the member works where the image put the project. Clones in separate sandboxes share a path without sharing storage, and sharing needs no volume. The default sandbox may be a member's own (`x-default`), in which case seeding reads that member's `path` before it starts and the final write replaces its working tree at the end.
- **`local`.** Works without isolation, with `path` and the clones relative, under the sandbox's per-sample directory. Members' commands run on the host as the user that owns the hub, so a member can write the hub directly, bypassing its checks and the bus; `local` runs need trusted members.
- **Bridged members** run in any of these. Their CLI calls the tools through the bridge as the member; the evidence marks those calls `via="bridge"`.

### The end of the swarm

Once every member that started has ended and, under users isolation, been reaped, and before the final step, `path` in the sample's default sandbox is made the tip of `branch`:

- **Tracked and untracked files are the result's.** Every file the result commit tracks is written as it is there, and every other file in `path` that the result's ignore rules do not match is removed. Ignored files (a virtualenv, build artefacts, the image's caches) stay.
- **`path`'s own `.git` is left as it is.** The write uses the harness's own repository in the default sandbox, kept outside `path` and made at seeding, which holds the base, and runs with `path` as its working tree, reading no configuration, hooks or attributes from `path` or its `.git`. So `path`'s repository still has `HEAD` at the base, its history and its tags, and the team's change is its working tree's difference from the base, as a single agent would have left it: `git add -A; git diff --cached <start commit>` and `git checkout <base commit> <files>` work unchanged.
- **Files arrive byte for byte**: no attribute or filter converts them.
- **The write replaces, never follows**, whatever entry is in its way below `path`. Under users isolation it runs as root, and the start applies isolation's own rule for homes and shares to `path` and every directory above it: each must be a real, root-owned directory not writable by group or others (created so where missing), so neither can be swapped for a link; a `path` under `/tmp` is refused.
- **It is skipped** when a started member's reap did not finish, leaving `path` as it was; a member the controller never started has no clone to wait for.

In a shared sandbox `path` is the seed's working tree throughout, since members work in their clones, unless a member writes there by its absolute path. In a member's own default sandbox `path` is that member's clone, whose uncommitted changes and untracked files the write replaces or removes, while its `.git` (the member's branches and commits) stays as the member left it. Without isolation, a sandbox process that outlives its call (a detached job, or a command still running when its member was cancelled) can change `path` after the write, unrecorded; the swarm adds no step to stop it, and a task that needs a guaranteed scorer input uses users isolation.

`SwarmResultRecord` gains `git_seed_commit` and `git_result_commit`, both `None` without the channel; `git_result_commit` is the commit written to `path`, and also `None` when the write was skipped or failed, which the `git_final` event explains. A final write that fails never fails the sample.

### Evidence

- **Pushes** are records of the `git` channel, with ids `g-<n>`. A push's `sent` and `delivered` evidence carry, as the record's operation data and the channel's delivered mapping: the branch, its old and new tips, the commits the push brought to the hub (id, claimed author and timestamp), and each file the push changed on the branch (path, change kind, size and blob hash), but no content. The record's payload is empty: what a push carries is in the hub, at the commits the record names. Refusals at `admit()` (the branch moved, not a fast-forward) are `sent` events with the refusal; refusals by the intake checks are the tool call's error in its `ToolEvent`.
- **Fetches** are `read` events of the pushes each brought, with those pushes as `depends_on`.
- **`git_seed`**, a `SwarmEvent` with no member, carries the base and seed commits and each member's clone path; **`git_final`** carries the result commit, the final write's outcome (`ok`, `skipped` with the unreaped members, `error`) and the saved repository's outcome.
- **The hub is saved with the sample.** After the final write, whichever way the swarm ends, the hub's repository (its branches, the base and seed trees and every pushed commit, shallow at the base) is saved as one archive in a per-sample part of the `.eval` log, through the inspect_ai API for binary sample parts this design assumes. Any pushed commit can be checked out from it alone. A `.json` log gets no archive (`unsupported` in `git_final`); a failure to save is recorded and does not fail the sample.
- **Metrics.** The existing per-channel communication metrics count each member's pushes (records) and fetches (reads); the channel adds no metric fields.

Paths, branch names and commit metadata are JSON strings in event data, never rendered as Markdown; bytes that are not valid UTF-8 are recorded escaped, so no push is refused for its names. The implementation bounds a push's file list, recording its full count. The user docs own the field list, and [swarm-event-types.md](swarm-event-types.md) gains `git_seed` and `git_final`.

**How this meets the attribution need.** Who: the member that pushed, from the runtime. What: every file change in the pushed commits, however it was made, with content in the saved hub. When: the push, and the commits' own timestamps as the member's git wrote them. Not recorded: work that is never pushed, intermediate states between commits, history a member rewrote before pushing, transfers between clones outside the tools, and reads.

## Alternatives considered

**The git-backed filesystem** (`swarm-git-filesystem.md`). The two designs share the hub in the host, its intake in a quarantine, the transfer of commits as bundles through the provider's calls, the per-topology checkout locations, the final write's rules under isolation, and the saved history. They differ in who moves changes and who resolves conflicts:

| | Git-backed filesystem | Git channel |
|---|---|---|
| Sharing | automatic, at every turn boundary of the member's own loop, on `sync_files`, and at its end | only when a member calls `git_push`; peers' work arrives only on `git_fetch` |
| Conflicts | resolved by the harness, line by line, the version synced last winning, every overwrite recorded | refused at push; resolved by the member with git, nothing overwritten |
| What members see | plain files with no `.git`; told about syncing or only that files change | a git clone with the task's history; told to use git |
| Writes under a member mid-turn | an update can overwrite a background write | never: the harness writes a clone only when making it |
| What is recorded | every change in the checkout at each sync, pushed or not | only pushed commits |
| Scorer's `path` | exactly the final tree, no `.git`; diffs through `swarm_diff()` | the result as `path`'s working tree, its `.git` and history intact |
| Bridged members | refused (no turn boundaries) | supported |
| Runtime hooks | swarm start, each member's start, every turn boundary of its own loop, the end of a hold, each member's end, swarm end | swarm start and swarm end |
| inspect_ai additions | binary sample parts; a working-directory scope without a user | binary sample parts |
| Depends on members | nothing: syncing works whatever members do | members fetching, integrating and pushing; work not pushed is lost |

Choose the git-backed filesystem for arms where file sharing must not depend on members' git discipline, or where every change must be attributed, pushed or not; choose the git channel for arms that study agents collaborating through version control, for bridged members, and for repository tasks whose scorers need the task's own repository. Both can be built: the hub, its intake, transfers, the final write and the saved history are one module the two channels share.

**CLI-only, with a remote in the sandbox.** A bare repository in a shared sandbox gives members `git push` for free, but members can rewrite it directly, a shared sandbox cannot say who pushed, and per-member sandboxes cannot reach it. A git server in a service container needs network between member sandboxes, which per-member topologies usually deny, and attributes pushes only by address. A remote helper that tunnels to the host through Inspect's sandbox service needs a helper program and its runtime in every image, and a second transport beside the provider's calls. Rejected: each loses attribution or the intake, or costs image changes, for a convenience the tools give with one line of the preamble.

**Tools for every git operation** (`git_commit`, `git_merge`, `git_status`). Works for members without a shell. Rejected: it reimplements git's interface, which agents already know, and still leaves conflict resolution, which is editing files, to some other tool.

**A `git_pull` tool that also merges.** Rejected: the harness would change the member's working tree mid-turn, under its running processes, and would pick merge over rebase for it.

**Sending the task's whole history to the hub.** Rejected: repository histories exceed the sandbox's read limit, every clone and the saved archive would carry them, and the members' sandboxes already hold them.

**A history-free seed** (a root commit holding `path`'s files). Rejected: commit ids would differ from the task's, so a scorer's base commit would not be an ancestor of the result, and a member's clone in its own sandbox could not share history with the image's repository.

**Force pushes and branch deletion.** Rejected: either would let one member discard a peer's pushed work and the record of it.

**Pushes outside the bus.** Rejected: the bus gives a push its sender binding, evidence, storm controls and critical-path links for free, and its compare-and-swap between `admit()` and `apply()` is exactly the fast-forward check.

**Telling members about new pushes unprompted** (a notice in their conversation). Rejected for now: the swarm adds nothing to a member's conversation for the shared memory either (decision: Ransom, 2026-10-27), and a fetch is one tool call ([Not this design](#not-this-design)).

## Compatibility and migration

- **inspect_swarm.** A new channel, `git()`, exported, and `"git"` accepted by `swarm_bridged_tools()`; nothing changes for swarms without it. New `SwarmResultRecord` fields default to `None`, so earlier records load.
- **Eval logs.** New communication records of channel `git` and `SwarmEvent` kinds `git_seed` and `git_final`, needing no schema or viewer change; `.eval` logs gain a per-sample part holding the hub's archive.
- **inspect_ai.** Saving the hub needs an API for a binary part attached to a sample; the `inspect-ai` floor rises to the release that provides it. Nothing else in the channel needs a new inspect_ai.
- **Tasks and images.** Every sandbox the channel uses needs `git` 2.25 or newer (Ubuntu 20.04's), as does the host. In per-member sandboxes, a repository at `path` must hold the seed's base, which an image built from the same commit does. Under users isolation `path` and the directories above it must satisfy isolation's directory rule, and members must be able to read `path`'s repository. In a shared sandbox, environments built against `path` do not see members' clones ([Members' clones](#members-clones)). Submodules are refused.
- **Providers.** Docker and `local`. On inspect_k8s_sandbox file calls take no user, so under users isolation member-side transfers must go through exec; the implementation settles which calls it uses, and the start refuses a provider it cannot drive.

## Security

**Untrusted input that reaches the new code**, all written by members, whose tools run model output:

- **Bundles from a member's clone.** The member controls its clone and its git, so a bundle can be crafted. The host fetches it with the harness's configuration into a quarantine, and refuses it unless every object it brings passes git's strict checks (which refuse malformed objects and paths a checkout cannot hold, such as `.git` in any case), it brings no gitlink, no file it adds or changes is over `max_file_size`, and it fits the sandbox's read limit; only then do its objects enter the hub. The hub never checks anything out on the host. Bounding the resources a crafted pack's fetch uses (memory, disk, time) is the implementation's.
- **Branch names**, which reach peers' tool results and the evidence: valid git branch names (no control characters, spaces or `..`) of at most 200 bytes. Tool results otherwise show only push ids, member names and abbreviated commit ids, never file names, commit messages or content.
- **A clone's configuration and hooks.** The tools run git in a member's clone only as that member, during that member's tool call, so a hook or helper it planted runs with its own rights, as it could run it itself. The harness's repository in the default sandbox and the hub are never configured from members' content, and the final write reads nothing from `path`'s `.git`.
- **`.gitattributes` and `.gitignore` in the tree.** In members' clones they act as git makes them act, for the member that checks them out. The final write overrides attributes, so no conversion or filter applies; ignore rules only decide which unshared files in `path` stay, and in a shared sandbox `path` has none the seed did not have.
- **Tree content checked out by peers.** A symbolic link or executable a peer pushed is checked out by a member that merges it, and a file a peer pushed (a test, a build script) runs in the identity of the member that runs it, as with any shared repository ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)). A scorer that follows a symbolic link in `path` follows what members pushed.

**What it does not guarantee.** In the `local` sandbox the hub is within members' reach. In a shared sandbox without isolation, members can change each other's clones and exchange commits outside the tools, unrecorded. Without isolation, a sandbox process that outlives its call can change `path` after the final write. Under isolation, reaping's own limit applies ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).

## Test environment

The hub, the tools, seeding, clones and the final write are tested without Docker, with the `local` sandbox and `git` on the host, which the CI runners have. Tests that need Docker (users isolation's identities and the root final write, per-member sandboxes, a seed from an image's repository) are marked `slow` and skipped in CI, as the existing Docker tests are; no new job and no secret. No test needs a model provider.

## Implementation plan

1. **The hub and transfers.** Host and sandbox git checks, seeding (base, seed and the shallow hub), the harness's repository in the default sandbox, clones per topology, fetch (incremental, with the fallback after the base), push intake in a quarantine with its checks, and the final write, driving the `local` sandbox. Files: `src/inspect_swarm/_git.py`, `tests/test_git_channel.py`.
2. **The channel and the runtime.** `git()` and its construction refusals in `swarm()`, the channel state with `push` records, `admit()`'s compare-and-swap and `apply()`, `git_fetch` and `git_push` with their `bus.read` reports, the preamble, seeding and clones after isolation's setup with the time cap derived after them, the identity scope's `cwd` under isolation, the final write after the census point, `git_seed` and `git_final` events, and the record fields. Files: `src/inspect_swarm/_channel/git.py`, `src/inspect_swarm/_swarm.py`, `src/inspect_swarm/_controller/_control.py`, `src/inspect_swarm/_isolation.py`, `src/inspect_swarm/_evidence.py`, `src/inspect_swarm/_record.py`, `src/inspect_swarm/__init__.py`, tests.
3. **Bridged members.** `"git"` in `swarm_bridged_tools()`'s table and accepted beside bridged members by `_check_bus_channels()`. Files: `src/inspect_swarm/_bus/_bridged.py`, `src/inspect_swarm/_swarm.py`, tests.
4. **Topologies under Docker.** Users isolation, per-member sandboxes and a SWE-bench-shaped seed, with slow tests and a compose file under `tests/git_channel/`. Files: `tests/test_git_channel_docker.py`.
5. **The saved hub.** The archive in a per-sample part of `.eval` logs and `git_final`'s outcome for it, once inspect_ai's binary-part API is released; raise the `inspect-ai` floor. Files: `src/inspect_swarm/_git.py`, `pyproject.toml`, `uv.lock`, tests.
6. **Docs and an example.** A `docs/git.qmd` page (configuration, what members are told, conflicts, environments in shared sandboxes, the evidence and the saved hub), the channel in `docs/channels.qmd`'s list, topology notes in `docs/sandboxes.qmd` and `docs/isolation.qmd`, the new kinds in [swarm-event-types.md](swarm-event-types.md), and `examples/git_channel.py`: three `bash()` members fixing a small repository in a shared sandbox.

## Open questions

- **Which git design to build: this one, the git-backed filesystem, or both.** See the comparison under [Alternatives considered](#alternatives-considered). Recommendation: build this channel first. It is the smaller runtime change (hooks only where the swarm starts and ends, none per member or per turn, and no harness merge), serves bridged members and repository tasks whose scorers need the task's repository, and its hub, intake, transfers and final write are the module the git-backed filesystem would reuse; keep the git-backed filesystem for arms whose file sharing must not depend on members' git discipline.
- **Whether the channel ships before the saved hub.** Steps 1 to 4 do not need inspect_ai's binary-part API; without step 5 a sample records each push's commits, files and blob hashes, and the result is in `path`, but the content of pushes that are not in the result is lost with the sandbox. Recommendation: ship steps 1 to 4 when ready and add step 5 when the API is released.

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
