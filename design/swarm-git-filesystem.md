# Inspect Swarm: a git-backed filesystem for members

## Overview

With `channels=["git_filesystem"]`, every member of a swarm works in a directory of its own, its *checkout*, holding a copy of the team's shared files, and the swarm keeps the copies in step through a git repository that only the harness controls. The repository is seeded from a directory the task prepared. At each of a member's turn boundaries the swarm *syncs* its checkout: it records what changed there since the last sync as one commit, merges that into the repository, and writes the merged result back into the checkout, so the member starts every turn with its peers' latest changes. When every member has ended, the final tree is written back to the task's directory for the scorer.

Merges never stop for a human: edits to different parts of a file combine, and where two members changed the same lines, or one changed a file the other deleted, the version synced last wins. A `sync_files` tool syncs mid-turn, which is how background work is shared sooner. Checkouts have no `.git`, so members work on plain files (a repository a member creates inside is shared as files, its history kept private, though a peer's file arriving at the same path replaces it) and are told either how syncing behaves or only that peers' changes can appear between turns.

Because each change comes out of one member's checkout, the log says who changed which file, at which sync, and what changed, whatever made the change: a tool call, a redirect, a script or a background process. Every sync is a swarm event naming the member, the files it changed and the repository commits; the repository's whole history, which holds the content, is saved with the sample in the `.eval` log, so an analysis can read any member's tree at any sync. The mechanism is the same whether members share one sandbox, run as separate Linux users in it, or have sandboxes of their own: the repository lives in the swarm's host process, and changes move as git bundles.

## Why

Two needs meet here.

- **Who wrote which file, when, and what.** In an internal user's runs the most important file changes were made by a command, a redirect or a script, so their content is in no tool argument, and in a shared sandbox nothing says which member's command it was. Today shared files are "observed, not recorded" ([Channels](../docs/channels.qmd#shared-files-are-observed-not-recorded)).
- **Shared files that do not change under a member mid-turn.** In a shared directory a peer's half-finished edit, or a broken build, lands in a member's working tree while it runs its tests. Users isolation leaves sharing to a `rw` share with the same problem, and per-member sandboxes share nothing unless the task mounts a volume.

A passive audit of shared directories cannot name the writer in a shared sandbox ([Alternatives considered](#alternatives-considered)). Giving each member its own directory and moving changes between them at known points answers both needs: a change is attributed by the directory it came out of, and a member sees peers' work only at its own turn boundaries.

## Goals and non-goals

Goals:

- A `@swarm_channel` factory, `git_filesystem()`, with plain-value configuration, that gives each member a private checkout of one shared tree and syncs it at the member's start, at each boundary of its own loop, on request, and at its end.
- Conflicts resolved automatically and deterministically, with the version synced last winning, and every overwrite recorded.
- Members that work on plain files; what they are told about syncing is a setting.
- One mechanism for the shared sandbox, users isolation and per-member sandboxes.
- Evidence that meets the attribution need, with the repository's whole history kept with the sample.
- An honest statement of what is not shared, not recorded, or can be lost.

Non-goals:

- **Git as a tool for members.** Members do not commit, branch or read the shared repository's history; full git support would be a separate `git` channel that does not look like a filesystem ([Not this design](#not-this-design); decision: Ransom, 2026-12-04).
- **Bridged members.** A bridged CLI runs its own turns, which the swarm does not see ([Members the channel refuses](#members-the-channel-refuses)).
- **Recording what happens between syncs**, reads, and changes outside the checkout.
- **Containment**, which the topology decides ([swarm-sandbox-isolation.md](swarm-sandbox-isolation.md#security)).
- **Changing the `filesystem` channel**, which stays the default.
- **Designing inspect_ai's per-sample log parts.** This design assumes inspect_ai can write a binary part attached to a sample in an `.eval` log and read it back (decision: Ransom, 2026-12-04).

## Current behaviour

### Channels and the runtime

- `Channel` holds configuration; `check()` sees the roster at `swarm()` time, `open()` gives each run a `ChannelState`, and `instructions()` gives each member preamble text (`src/inspect_swarm/_channel/_channel.py`). A channel with tools has a state, a `name` and a `prefix` (`src/inspect_swarm/_bus/_bus.py`); `reach="member"` also gives its tools to nested loops a member gives `swarm_tools()`.
- `filesystem()` is an instructions-only channel (`FilesystemChannel` in `src/inspect_swarm/_channel/filesystem.py`): it tells members to share files in `/shared`, append to `/shared/notes.md` and work in `/scratch/<member>`, creates nothing and records nothing. `_swarm.py` already treats it specially when it builds the preamble and checks the topology (`_check_member_sandboxes()`).
- No channel has a hook at a member's start, at its turn boundaries or at its end. The runtime has such points for its own features: users isolation sets up before the controller starts (`setup_isolation()` in `src/inspect_swarm/_isolation.py`, called from `_swarm.py`) and reaps a member's processes inside the member's end, before its result is recorded (`src/inspect_swarm/_member.py`); the member's turn gate (`MemberGate.before_turn()` in `src/inspect_swarm/_seam.py`) runs at every boundary of the member's own loop and returns without an `await` when no callback is registered.
- With a result contract that has a verifier, each submission and each persistent member's answer is verified while the swarm runs (`_take_verdict()` in `src/inspect_swarm/_controller/_control.py`), so an `artifact` task's verifier reads the environment then, and again in the final step after the members stop (`_take_final_verdict()`). No example or task in the satellite checkouts gives an artifact result a verifier.
- The `local` sandbox resolves an absolute path on the host itself, shared by every sample, and a relative one under its own per-sample temporary directory, removed when the sample is cleaned up (`LocalSandboxEnvironment` in `inspect_ai.util._sandbox.local`).
- Bridged members reach only the `messages` and `shared_memory` channels; `swarm()` refuses a bridged member beside any other channel with records (`_check_bus_channels()` in `_swarm.py`).
- Users isolation's setup refuses a home or share whose path, or any directory above it, is a symlink, is not owned by root, or is writable by group or others, so that no member can move or redirect it (`_CHECKS` in `_isolation.py`; [swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)). It is not combined with per-member sandboxes.

### Turn boundaries

A boundary comes before each generation of the member's own loop, with no model or tool call of that loop in flight ([swarm-turn-seam.md](swarm-turn-seam.md)); nested loops run inside a turn. A persistent member is held idle at a boundary after each answer ([swarm-persistent-members.md](swarm-persistent-members.md#the-idle-hold)). Background work runs beside the loop and is drained when the agent returns ([swarm-background-members.md](swarm-background-members.md)). A bridged CLI has no boundary, and a final turn has none after it.

### Sandbox topologies and who uses each

- **One shared sandbox**, the default ([Sandboxes, Shared](../docs/sandboxes.qmd#shared)). `examples/shared_sandbox.py` runs `bash()` members there with the `filesystem` channel, as the default user, root in the examples' images.
- **Users isolation** in the shared sandbox ([swarm-sandbox-isolation.md](swarm-sandbox-isolation.md)): each member is `swarm-<member>`, with a private home (`/scratch/{member}` by default) and the shares the eval author lists. Tested in `tests/test_isolation*.py`; no example uses it.
- **A sandbox per member** ([Sandboxes, Per member](../docs/sandboxes.qmd#per-member)). `examples/proof_swarm.py` gives each member a container whose working directory is a `/workspace` volume; its first member's service is the sample's default (`x-default` in `examples/proof_swarm.yaml`), so the sample has no default sandbox apart from a member's.
- **A shared volume** between per-member sandboxes (`filesystem(shared_volume=True)`) and **bridged members** are used in tests only.
- Outside this repository, no task in the satellite checkouts (inspect_evals, inspect_swe, inspect_flow, inspect_scout) builds a swarm.

### Git and Inspect's sandbox limits *(spike)*

Checked with git 2.43 on the host, in throwaway scripts:

- `git add -A` through a separate git directory records a nested repository as a gitlink with none of its files. Collecting the file list directly, pruning every `.git`, filtering it with `git check-ignore --stdin` and staging it with `git update-index --add --stdin` stores its files as ordinary files and honours `.gitignore`.
- `git merge-tree --write-tree -X theirs` (`-X` arrived in git 2.43) merges in a bare repository: overlapping edits take the second commit's side, non-overlapping ones combine, and two concurrent appends keep only the later one. A modify/delete conflict is left unresolved, with the modified version in the tree.
- Fetching a bundle runs no object checks: a tree with a `.git` entry was accepted, and a later checkout of it failed with `invalid path`.
- Checking a tree out into a directory that is a symlink writes into the symlink's target.
- Checking out a tree whose file replaces a directory holding a nested `.git` or ignored files deletes them (`read-tree --reset -u` and `reset --hard` alike).
- Inspect's sandbox limits cap a file read from a sandbox at 100 MiB and a command's output at 10 MiB by default (`inspect_ai.util._sandbox.limits`).

### Tests and CI

Tests marked `slow` need Docker and run only with `--runslow` (`tests/conftest.py`); no workflow in `.github/workflows` passes it.

## Design

### At a glance

```python
from inspect_ai.agent import react
from inspect_ai.tool import bash

from inspect_swarm import git_filesystem, member, swarm, swarm_tools

solver = swarm(
    members=member(react, args={"tools": [bash(), swarm_tools()]}, count=4),
    channels=[git_filesystem(path="/workspace")],
)
```

The task's sandbox image has `git`, and the task puts its starting files in `/workspace`. `swarm_tools()` gives members `sync_files`. Each member works in `/scratch/<member>/work`, which starts with those files. When the swarm ends, `/workspace` holds the merged result, and the `.eval` log holds the repository's history.

### Configuration

```python
# src/inspect_swarm/_channel/git_filesystem.py
@swarm_channel
def git_filesystem(
    path: str = "/workspace",
    describe: Literal["sync", "directory"] = "sync",
    exclude: Sequence[str] = (),
    max_file_size: int = 10 * 1024**2,
) -> Channel:
    ...
```

- **`path`**: a normalised directory in the sample's default sandbox; a relative one resolves against the sandbox's working directory, as Inspect's own sandbox calls resolve it, so task setup (a sample's `files`) and a scorer's `sandbox()` calls find it by the same path. In the `local` sandbox, whose working directory is a per-sample temporary directory and whose absolute paths are the host's, shared by every sample, `path` must be relative and must resolve inside that directory, symbolic links included, so `..` components and links that lead out are refused. Its content seeds the repository when the swarm starts (an absent directory seeds an empty one), and the repository's final tree is written back to it when the swarm ends.
- **`describe`**: what members are told ([What members are told](#what-members-are-told)).
- **`exclude`**: patterns in `.gitignore` syntax for files that are not synced, applied with the `.gitignore` files in the tree, which are honoured as git honours them.
- **`max_file_size`**: files larger than this are not synced; each sync's evidence lists the ones it skipped.

Each member's checkout is at a fixed place per topology ([Sandbox topologies](#sandbox-topologies)): `path` itself in a member's own sandbox, and `<home>/work` in a shared sandbox, where `<home>` is users isolation's `home` for the member or, without isolation, `/scratch/<member>`. In the `local` sandbox, where an absolute path is the host's and shared by every sample, the checkouts are `scratch/<member>/work` under the sandbox's own per-sample directory instead. The preamble and the `fs_seed` event give each checkout's actual path.

The arguments are plain values, so two arms that differ in any argument are distinct in an eval set ([swarm-api.md](swarm-api.md#task-identity-what-makes-two-arms-distinct)). The channel has `reach="member"`, a state, a `name` and a `prefix`, and delivers no bus records ([Alternatives considered](#alternatives-considered)).

What `git_filesystem()` and `swarm()` refuse at construction, with `ValueError` naming the argument:

- a `path` that is not normalised;
- the channel beside the `filesystem` channel, since both describe members' working files;
- the channel beside an `artifact_result()` with a verifier, since the verifier would check `path` during the run, which holds the team's tree only at the end ([Not this design](#not-this-design));
- a bridged member ([Members the channel refuses](#members-the-channel-refuses));
- a member that chooses its own name, since its checkout's path would show the name the swarm gave it, and a member named `.` or `..`, whose checkout would not be a directory of its own.

What the swarm refuses when it starts, with `RuntimeError` naming the sandbox or path: no `git` on the host, or one older than 2.43, the first whose `merge-tree` takes `-X` (decision: Ransom, 2026-12-04); no `git` in the sample's default sandbox or in a sandbox a member uses; in the `local` sandbox, a `path` that is absolute or resolves, through `..` or a symbolic link, outside the sample's directory; in a shared sandbox, a resolved `path` that is, contains or lies inside the checkouts' tree (`/scratch` without isolation, the homes' tree under it) or a `rw` share; a `path` that exists and is not a directory; a seed whose bundle is larger than the sandbox's file-read limit; and, under users isolation, a `path` members could redirect or write ([The end of the swarm](#the-end-of-the-swarm)).

### The repository and the checkouts

The repository, the *hub*, is a bare git repository in a temporary directory of the swarm's host process, one per swarm run, owned by the harness and removed when the run ends, after its history is saved ([The end of the swarm](#the-end-of-the-swarm)). Its configuration, attributes and hooks are the harness's; members never reach it. Changes reach it and leave it as bundles that sandbox commands produce and apply.

Each member has a checkout in the sandbox it works in, and beside it, outside the checkout, a git directory the sync commands use. The checkout holds plain files, with no `.git`. The host records, for each member, its *base*: the hub commit whose tree the checkout holds apart from the member's own changes since. The git directory is a cache the harness rebuilds from the hub and that record whenever it is missing or unusable.

**What is synced.** The hub tracks files, symbolic links and the executable bit, as git does. It does not track empty directories, ownership, other permission bits or timestamps. A snapshot collects the checkout's files itself, pruning every `.git` directory or file at any depth, and skips what `exclude`, the tree's `.gitignore` files and `max_file_size` leave out, and any path a checkout could not hold. Only a file that is gone is a deletion: a path the member's base tracks that is still present but now skipped (grown past the size cap, newly ignored) keeps its shared entry, as git keeps an ignored tracked file, and the sync's evidence lists it as skipped. It stays in the member's checkout as private content. So a repository a member creates or clones inside its checkout is shared like any other directory, its files synced and its `.git` never: the member's local history stays private (decision: Ransom, 2026-12-04). `.git` cannot be carried: git refuses to check out a `.git` path, a file-by-file merge would corrupt a repository, and its hooks would run one member's code as another. A `.git` already at a checkout's path is left as it is. Private content (a nested `.git`, ignored or oversized files) is otherwise left alone, except where an incoming shared path needs its place: then the shared path wins and the private content is deleted, and the sync's evidence lists what was deleted (decision: Ransom, 2026-12-04).

**Seeding.** When the swarm runs, before the controller starts and after users isolation's setup, the swarm snapshots `path` in the sample's default sandbox by the same rule as the hub's first commit. As with isolation's setup, the swarm's time cap is derived after seeding, so seeding is not counted against it.

**A member's start.** Before its agent runs, the member's checkout is created if absent and brought to the hub's current tree (not the seed's, since peers may have synced already): files the tree has are written, and files the hub would track that the tree lacks are removed. Ignored files and `.git` directories are left unless they block an incoming path. This is the member's first sync, trigger `start`.

### When syncs happen

A sync is a push followed by an update: the member's changes go into the hub, then the hub's head comes back into the checkout.

| Trigger | When | Push | Update |
|---|---|---|---|
| `start` | the member starts, before its agent | no | yes |
| `boundary` | every boundary of the member's own loop, before its boundary callbacks run | yes | yes |
| `release` | a boundary at which the member was held (a persistent member's idle hold, an operator's pause, any boundary callback), when the hold ends, if the hub has moved | if the checkout changed | yes |
| `tool` | the member, or a nested loop it gave `swarm_tools()`, calls `sync_files` | yes | yes |
| `end` | the member's agent and background work have ended and, under users isolation, its processes have been reaped | yes | no |

So a member's own loop never generates with peer changes older than its last boundary, and its changes are in the hub before any hold, so peers waiting on a persistent member's answer see its files. A turn with no boundary after it is covered by the `end` sync.

**Guarantees, for every trigger:**

- **One sync per member at a time.** A member's syncs run one after another, and none starts, nor does the member's next model call, until every sandbox command of an earlier one has stopped, including one whose host-side call was cancelled or timed out while its command ran on; the hub integrates one push at a time across members.
- **Accepted pushes are atomic and durable.** The hub's head moves only to a commit whose tree passed the hub's checks ([Integrating a push](#integrating-a-push)); a push that fails or is cancelled before acceptance leaves the hub unchanged. Once accepted, the member's base becomes the commit holding its snapshot, so the change survives a failed or cancelled update and no later sync pushes it again; the evidence records the push's and the update's outcomes separately.
- **Every update brings the checkout to the head.** An update overwrites every path that differs between the member's base and the hub's head, and the head becomes the base, so a member always starts a turn with its peers' latest changes (decision: Ransom, 2026-12-04).
- **Writes during a sync.** Every write made before a push's snapshot is pushed. A write the member's background work makes during the sync itself, from the snapshot to the update's write of the same file, to a file the update changes, can be lost: it is overwritten or, when a process holds the file open, goes to the file the update replaced. A write during the sync to a file the update does not change is pushed at the next sync (decision: Ransom, 2026-12-04).
- **A member never generates without its peers' latest changes.** A sync either finishes, its push accepted (or nothing to push) and its update complete, or the member does not reach another model call. Both steps are idempotent: a push snapshots the same tree on the same recorded base, and an update is a forced checkout of one target. A step that fails (a command error, a timeout, a refused tree, a transfer over the sandbox's limits) is retried at once, a small fixed number of times; if it still cannot finish, the sync fails as a member error and the member ends `errored`, which ends the sample, as any member error does. A failed push runs no update, so the member's unpublished work is never overwritten. This holds for the `start`, `boundary`, `release` and `tool` syncs. An update cancelled because the member is ending is not retried; the `end` sync then pushes nothing, since its snapshot would mix the member's work with the harness's partial writes, and the record says the hub's final tree may be incomplete ([Failures](#failures)).
- **Files arrive byte for byte.** No attribute, filter or line-ending conversion changes a file between one checkout and another: the harness's configuration overrides whatever `.gitattributes` files the tree holds.
- **Members' identities.** Every git command in a checkout or its git directory runs as the member's user under users isolation (the sandbox's default user otherwise).
- **No sync runs member-controlled code.** Git reads only the harness's configuration: none from the system, the member's home, the tree or the member's git directory, so no hook, helper (`core.fsmonitor`, a filter, a credential or merge driver) or alias a member planted runs. Each sync command runs git against a git directory it creates for itself with the harness's configuration, using the member's cached objects only as data. So the `end` sync, which runs after reaping, starts no member process, and reaping's result stays the member's last.
- **Time.** A sync's time counts as the member's, like a tool call's. The `end` sync and the final write are bounded by a timeout and never replace the member's own ending.

Each mechanism is small: a hook in the member's gate beside `loop_bound`, calls in the member wrapper beside reaping, a per-member lock and a hub lock, the host's record of each member's base, a bounded retry, and a per-command git directory.

### Integrating a push

The member's bundle carries a commit whose tree is the checkout's current tracked content. The hub reads only that tree. It checks every path in it (no `.git` component, no `.` or `..`, no gitlink, nothing git would refuse to check out) and, when they pass, makes the snapshot commit itself on the base it recorded for the member, authored by the member and naming the sync. Whatever parent the member's git directory gave the commit is ignored, so a change to that directory cannot change what a push is based on. The spike shows why the hub must check paths: fetching a bundle runs none of git's object checks, and one bad path would make every peer's update fail. A tree with a refused path, or a bundle the hub cannot read, fails the sync; the next sync rebuilds the member's git directory first.

When the hub's head is still the member's base, the snapshot commit becomes the head. Otherwise the hub merges it into the head over the base, as a merge commit, and the merge never fails and never leaves conflict markers:

- edits to different parts of a text file combine, as git merges them;
- for overlapping edits, the snapshot's side wins;
- for every other conflict (a file changed on one side and deleted on the other, a file against a directory, binary content), the snapshot's version of the path wins: its content, or its absence.

That is "the version synced last wins", applied at the level of lines where git can merge and of whole paths where it cannot (decision: Ransom, 2026-12-04). The sync's evidence lists every path where the snapshot replaced a change a peer pushed since the member's base, with those peers' names.

### What members are told

The channel's paragraph in each member's preamble names the member's checkout. The user docs own its exact text; it is a fixed template whose only variables are the checkout's path and `max_file_size`. Telling members more or less is a treatment, so `describe` is an argument and part of the arm (decision: Ransom, 2026-12-04).

- **`describe="sync"`** (the default) says that the checkout is the member's own copy of the team's files; that before each of its turns its changes are shared and the others' latest changes are brought in; that where it and another member changed the same lines since its last sync, the version synced last is kept; that changes made during a turn, by it or by processes it left running, are shared at its next turn or at once with `sync_files`; that a write its running processes make while a sync is bringing in changes to the same file can be lost; that a peer's file or directory arriving where it keeps an unshared `.git`, ignored or oversized file replaces that file; and that empty directories, ignored files, `.git` directories and files over the size limit are not shared. The member gets the `sync_files` tool.
- **`describe="directory"`** says only that the checkout is the member's working directory and that the other members work on the same files, so files can change between its turns. No tool, no mention of syncing or git.

Neither mentions the shared repository's history, and the checkout has no `.git` to look at.

**`sync_files`** takes no arguments. It runs a `tool` sync and returns one line of counts (files sent and received, from which members, changes replaced either way), never paths or content; a sync it cannot finish ends the member, as at a boundary.

### Background work

A member's background work (deepagent's background subagents, processes it left running) shares its checkout and is synced as the member's at its next sync of any trigger: the member's next boundary, or sooner when any of its loops calls `sync_files`. Background subagents given `swarm_tools()` get `sync_files` (the channel's reach is `member`). A sync does not stop background work, so a write made during a sync has only the weaker guarantee above; syncs do not hold the member, so a boundary callback's refusal of background work does not apply to them.

Processes a member leaves running after it ends write to a checkout nobody syncs again. Under users isolation they are reaped before the `end` sync, so that sync sees everything they wrote; without isolation, what they write after the `end` sync never reaches the hub or a peer.

### Sandbox topologies

The mechanism is the same everywhere: bundles move between the host and each sandbox through the provider's exec and file calls, and Inspect's sandbox limits bound each transfer.

- **Shared sandbox.** Each checkout is `/scratch/<member>/work`. Members are the default user, so a member can still write into a peer's checkout: the channel keeps members apart by convention, as the `filesystem` channel does.
- **Users isolation.** Each checkout is `<home>/work`, with its git directory in the home, created and synced as the member, so with `peers="none"` only the member (and root) can change it. `path` is written only by the harness, as root ([The end of the swarm](#the-end-of-the-swarm)).
- **A sandbox per member.** Each checkout is `path` in the member's own sandbox, so a member works where the image put the task's files, and separate sandboxes' checkouts share a path without sharing storage. Seeding reads `path` in the sample's default sandbox, which may be a member's own; the final write lands there too, replacing that member's ended checkout with the merged tree. Sharing needs no volume.
- **`local`.** Works without isolation, with `path` and the checkouts relative, under the sandbox's per-sample directory, so concurrent samples never share them; the non-Docker tests use it.

### Members the channel refuses

- **Bridged members** (declared, or in the `inspect_swe/` namespace), at construction: their CLI has no boundary the swarm sees, and `swarm_bridged_tools()` cannot serve `sync_files` (decision: Ransom, 2026-12-04). A custom agent with no boundaries is accepted because it is synced at its start and end and calls `sync_files` itself at points it chooses; a bridged CLI could be synced only at its model requests, which are not quiet points (its nested subagents, auxiliary requests and concurrent subagents may be mid-edit), and it cannot reach `sync_files`.
- **Members that choose their names**, at construction ([Configuration](#configuration)).

Every other member shape is supported: `react()`, `react(submit=False)`, `deepagent()` with or without background dispatch, persistent members, custom agents; the docs say a custom agent that opens no agent channel syncs only at its start, its end and through `sync_files`.

### The end of the swarm

Once every member has ended and its `end` sync has run, and before the final step, the hub's final tree is written to `path` in the sample's default sandbox by the rule a member's start uses: its files written, tracked files it lacks removed, ignored files and `.git` directories left unless they block a path of the tree, as at a member's start. A task repository's history in `path` therefore survives, and `git diff` there shows the swarm's work against it. Each member's checkout is left as its `end` sync left it, its last view, for per-member artifacts, except where the sample's default sandbox is a member's own: there the final write replaces that member's checkout with the merged tree.

**The final write cannot be redirected.** It runs as the sandbox's default user, root under users isolation, so under isolation `path` must be out of every member's reach for the whole run. The swarm's start applies isolation's own rules to it: `path` and every directory above it must be real directories, owned by root and not writable by group or others (created so where missing), as for a home or share; and every entry at or below `path`, `.git` and ignored files included, must pass the writability half of the check setup applies to a `ro` share: no entry members could write, no symbolic link whose target they could write, and no ACL that setup did not set ([swarm-sandbox-isolation.md](swarm-sandbox-isolation.md)). The check runs after isolation's setup and before any member runs, members are never root, and the write creates only entries owned by root and not writable by group or others, so no member can create, change, replace or redirect anything at, above or below `path` before it. A `path` under `/tmp`, for example, is refused. The write never follows a symbolic link it did not write. Without isolation members are already the default user, so the write gives them nothing they lack.

**The hub's history is saved with the sample.** After the final write, whichever way the swarm ends, the swarm saves the hub's full history as one git bundle in a per-sample part of the `.eval` log, through an inspect_ai API for binary parts attached to a sample, which this design assumes rather than designs (decision: Ransom, 2026-12-04). The channel waits on the inspect_ai release that provides that API. A `.json` log has no such part, so it gets no bundle; the `fs_final` event says so. A failure to save is recorded in `fs_final` and does not fail the sample. The bundle has no cap of its own.

### Failures

- **A push or an update that fails** after its retries ends the member `errored` (above), with an error naming the step and its cause; each attempt is recorded. A retry rebuilds the member's git directory from the hub first when it is missing or unusable.
- **A file that cannot be synced** (over `max_file_size`, or a name a checkout could not hold) is skipped and listed; it stays in the member's checkout, and the shared version, if any, is unchanged.
- **A transfer over the sandbox's limits** (a push or an update larger than a file read allows) cannot succeed on retry, so it ends the member at once; the docs name the limit, which only many large files changed in one sync reach.
- **The record.** `SwarmResultRecord.fs_incomplete` is `True` when the hub's final tree may lack a member's changes: a member's `end` sync failed, timed out or was cancelled before the hub accepted its push, or pushed nothing after an unfinished update, or the final write failed. It is `None` without the channel. `SwarmMetrics.fs_complete` is the matching harness-validity check.

### Evidence

`SwarmEvent`s of kind `sync`, written in the member's span with `member` set and `data["version"] = 1` ([swarm-event-types.md](swarm-event-types.md)), one per sync, and one each of kinds `fs_seed` and `fs_final`, with no member. A `sync` event carries:

- the trigger, the outcome of the push (`accepted`, `unchanged`, `error` with the error's type, `refused`, `timeout`) and of the update (`ok` with its retries, `failed`, `none`), the time and the seconds taken;
- the push's id (`g-<n>`, numbered across the run), or none when nothing changed;
- `commit`, the hub commit holding the member's snapshot, and `head`, the hub commit the update brought the checkout to (its new base), so an analysis can check out the member's own tree or the team's tree at any sync from the saved bundle;
- each changed path, with its change (`added`, `modified`, `deleted`), size and blob hash, but no content: the saved bundle is the one record of content, read at the commit the event names;
- the paths skipped for size, and `deleted_private`: the nested `.git`, ignored or oversized entries the update deleted because an incoming path needed their place;
- `replaced`: paths where this push replaced peers' changes, with the peers;
- `received`: the pushes the update brought into the checkout, by id and member, and the number of paths it changed.

`fs_seed` carries the seed commit, the paths skipped and each checkout's path; `fs_final` carries the final head, the final write's outcome and the private entries it deleted, and the bundle's outcome (`saved` with its size, `unsupported` for a `.json` log, or `error`). In the bundle, every snapshot commit is authored by its member and names its push id, so the history stands on its own as well as through the events.

Paths are JSON strings in event data, never rendered as Markdown. The user docs own the field list.

The metrics add per member `syncs`, `sync_retries` (failed attempts a retry recovered), `files_pushed`, `replaced` (paths where its push won over a peer's) and `overwritten` (its own changes a later push replaced), each defaulting to 0 so earlier metrics load.

### How this meets the attribution need

- **Who**: the member whose checkout the change came out of, resting on convention in a shared sandbox, on file permissions under users isolation, and on the sandbox with per-member sandboxes.
- **What**: each change, whatever made it: a tool call, a redirect, a script, a background process. The event names the paths and blob hashes; the content is in the saved bundle, at the commit the event names.
- **When**: the sync that carried it, so within the interval since the member's previous sync, usually one turn.
- **Dropped**, against a watcher polling every second: intermediate versions and short-lived files within a sync interval, writes a sync overwrote, changes outside the checkouts, ignored and oversized files, nested repositories' histories, and timing finer than a turn. Swarms without this channel get no file record, and `.json` logs, with no bundle, get no content, only the events' paths and hashes. Neither tracks reads.

## Alternatives considered

**A passive filesystem audit** (`filesystem_audit()`: a watcher in each sandbox streaming changes every second). Records without changing how members work. But in a shared sandbox no member can be named, since nothing unprivileged says which process wrote a file, and it needs long-lived remote processes a member can kill. Replaced by this design, which gets attribution by construction and needs no long-lived process (decision: Ransom, 2026-12-04).

**A hub in a sandbox.** No `git` needed on the host. Rejected: the default sandbox is often a member's own (`examples/proof_swarm.yaml`), where a root member could rewrite the hub, and changes would still cross sandboxes through the host.

**A checkout with `.git` and a shared remote.** Gives members git for free. Rejected: every git command a member runs races the harness's syncs, and members would track work through history, which Ransom asked to avoid.

**An all-or-nothing update** (when the member changed any file the update would write, write nothing and keep the base until a later sync). Closes the window in which a background write is lost. Rejected: a member would start turns without its peers' latest changes, which is what the channel is for (decision: Ransom, 2026-12-04).

**Skipping, per path, files the member changed since its snapshot**, and advancing the base. Keeps every background write. Rejected: the skipped path's base no longer matches the checkout, so the member's next push silently reverts the peer edit it never received.

**Pushes as bus records.** Would give delivery evidence and critical-path links with no new evidence kind. Rejected: a push is the harness's act at a boundary, not a member's message, so storm controls and refusals make no sense for it.

**Whole-file last-sync-wins.** Rejected: members editing different functions of one file would lose work at every overlap of their sync intervals.

**A `checkout=` argument.** Rejected: no task needs another place, and it needs placeholder, overlap and ownership checks of its own.

**A lifecycle API on `Channel`**, so third-party channels could do the same. Rejected for now: one channel needs it, and the hooks' ordering with reaping, holds and stops is the runtime's.

## Compatibility and migration

- **inspect_swarm.** A new channel and its export; nothing changes for swarms without it. New `SwarmResultRecord` and metrics fields default to `None` and 0, so earlier records and metrics load.
- **Eval logs.** New `SwarmEvent` kinds `sync`, `fs_seed` and `fs_final`; no inspect_ai schema or viewer change for them, since `SwarmEvent` data is inspect_swarm's. A sync's sandbox commands are ordinary `SandboxEvent`s in the member's span. An `.eval` log gains a per-sample part holding the hub's bundle; `.json` logs do not.
- **inspect_ai.** The channel needs inspect_ai's API for a binary part attached to a sample, which this design assumes; the `inspect-ai` floor rises to the release that provides it, and the channel waits for that release.
- **Tasks and images.** Every sandbox the channel uses needs `git`; the host needs `git` 2.43 or newer. `path` is rewritten at the end of the swarm, tracked content only, and under users isolation must satisfy the protected-path rule.
- **Providers.** Docker and `local`. On inspect_k8s_sandbox, file calls take no user, so under users isolation the member-side transfers must go through exec; the implementation settles which calls it uses, and the start refuses a provider it cannot drive.

## Security

**Untrusted input that reaches the new code**, all of it written by members, whose tools run model output:

- **File names and content in a checkout.** They reach the host only inside a bundle, from which the hub reads one tree with the harness's configuration (no hooks, no attributes from the tree, no filters or merge drivers but git's built-in ones) and refuses a path a checkout cannot hold, or a gitlink, before any peer receives it. Merging runs in the bare hub; nothing is checked out on the host.
- **A member's git directory.** The member can change it (it is the member's in every topology, or every member's when all are root). The harness takes only the tree from the bundle a sync command produces as the member, bases the commit on the base it recorded, and rebuilds the directory when it is unusable. Hooks and configuration a member plants there are never read ([When syncs happen](#when-syncs-happen)). A nested repository's `.git` is never synced, so its hooks and configuration never reach a peer.
- **`.gitattributes` and `.gitignore` in the tree.** Attributes are overridden so that no conversion applies; ignore files only decide what is not synced, which the member could decide by deleting files.
- **The final write** runs as root under users isolation, into a tree no member can write or redirect ([The end of the swarm](#the-end-of-the-swarm)).
- **The saved bundle** holds only hub commits, whose trees passed the hub's checks, and no hooks or configuration; checking one out is as safe as checking out the members' files.
- **Evidence.** Paths are recorded as JSON strings, and no content; `sync_files` returns counts and member names, never paths or content, so a peer's file names reach a model only by reading the checkout.

**What it does not guarantee.** In a shared sandbox without isolation a member can write into a peer's checkout, and that change is attributed to the checkout's owner. A file a peer will run (a test, a build script) runs in the peer's identity once synced, as with any shared tree ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).

## Test environment

The sync engine, the runtime hooks and the saved bundle are tested without Docker, with the `local` sandbox and `git` on the host, which the CI runners have. The tests that need Docker (users isolation's identities, permissions and protected `path`, per-member sandboxes, a seed from an image) are marked `slow` and skipped in CI, as the existing Docker tests are; no new job and no secret. No test needs a model provider.

## Implementation plan

1. **The hub and the sync engine.** Host git check, seeding, member start, snapshot (the file list, pruning `.git`, ignore rules and size cap), the hub's checks, integration with the conflict rule and the replaced-paths list, update with its bounded retry, deleting blocking private content, the host's base record, the per-command git directory with the harness's configuration, rebuild, the final write with its protected-path check, and the per-member and hub locks, driving the `local` sandbox. Files: `src/inspect_swarm/_gitfs.py`, `tests/test_git_filesystem.py`.
2. **The channel and the runtime hooks.** `git_filesystem()`, its construction checks and refusals in `swarm()`, the preamble text for both `describe` values, `sync_files`, seeding after isolation's setup with the time cap derived after it, the member wrapper's `start` and `end` syncs (the `end` sync after reaping), the gate's `boundary` and `release` syncs, an update's failure as a member error, and the final write. Files: `src/inspect_swarm/_channel/git_filesystem.py`, `src/inspect_swarm/_swarm.py`, `src/inspect_swarm/_member.py`, `src/inspect_swarm/_seam.py`, `src/inspect_swarm/__init__.py`, `tests/test_git_filesystem.py`.
3. **Evidence, metrics and the record.** The `sync`, `fs_seed` and `fs_final` events, the metrics fields, `fs_incomplete` and `fs_complete`. Files: `src/inspect_swarm/_evidence.py`, `src/inspect_swarm/_metrics.py`, `src/inspect_swarm/_record.py`, tests.
4. **The bundle in the log.** Saving the hub's history in a per-sample part of `.eval` logs, and `fs_final`'s bundle outcome, once inspect_ai's binary-part API is released; raise the `inspect-ai` floor to that release. The channel ships with this step. Files: `src/inspect_swarm/_gitfs.py`, `pyproject.toml`, `uv.lock`, tests.
5. **Topologies under Docker.** Users isolation and per-member sandboxes, with slow tests and a compose file under `tests/git_filesystem/`. Files: `tests/test_git_filesystem_docker.py`.
6. **Docs and an example.** A `git_filesystem` section in `docs/channels.qmd` (configuration, what members are told, what is not shared, which writes a sync can lose), the evidence, metrics and bundle in `docs/analysis.qmd`, the topology notes in `docs/sandboxes.qmd` and `docs/isolation.qmd`, the new kinds in [swarm-event-types.md](swarm-event-types.md), and `examples/git_filesystem.py` as `examples/shared_sandbox.py` with the channel, `swarm_tools()` and an image with `git`.

## Open questions

None open. Ransom's decisions of 2026-12-04 are recorded where they apply: what members are told, the conflict rule, bridged members, replacing the audit design, the host git requirement, the overwriting update, nested repositories, the saved bundle as the one record of content, retrying a failed update in place, refusing artifact verifiers, and incoming paths winning over private content.

## Not this design

- **Full git support for members**, as a separate `git` channel that does not look like a filesystem.
- **A checked update**, if the window in which a sync can lose a background write needs closing: when git refuses an update because the member changed a file it would write, push and update once more, then overwrite, recording any path overwritten that way.
- **A `union=` argument** naming append-only files whose concurrent appends both survive, if the `replaced` and `overwritten` evidence shows appends being lost. Union is unsafe on any file that is not append-only: on overlapping edits it keeps both sides, and the overwrite evidence records nothing.
- **Syncing bridged members at their CLI's model requests**, through a new inspect_ai hook in the bridge.
- **Critical-path links through the filesystem.** A `received` push is a dependency of the member's later work; the swarm's critical path could link it as it links board reads.
- **`swarm_wait` on peers' pushes**, so a member can wait for a file to change.
- **A cap on the saved bundle.**
- **In-loop verification of an artifact** ("stop when the tests pass"): writing the team's tree to `path`, or a verifier reading a hub commit, before each in-loop verdict.
- **Inline content or diffs in `sync` events**, for reading changes in the viewer without a git step.
- **Giving each checkout the seed's `.git` history** in a shared sandbox, so `git diff` against the task's base works inside a checkout.
- **A lifecycle API for third-party channels** ([Alternatives considered](#alternatives-considered)).
- **Combining with the `filesystem` channel or a shared volume**, if a task needs both a synced tree and a live shared directory.
