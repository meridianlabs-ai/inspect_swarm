# Inspect Swarm: a git-backed filesystem for members

## Overview

With `channels=["git_filesystem"]`, every member of a swarm works in a directory of its own, its *checkout*, holding a copy of the team's shared files, and the swarm keeps the copies in step through a git repository that only the harness controls. The repository is seeded from a directory the task prepared. At each of a member's turn boundaries the swarm *syncs* its checkout: it records what changed there since the last sync as one commit, merges that into the repository, and writes the merged result back into the checkout, so the member starts every turn with its peers' latest changes. When every member has ended, the swarm writes the team's change into the task's directory, the files the team added or changed and the deletions of files it removed, with the same final write as the git channel, and leaves everything else there as the task had it, the task's own `.git` and build outputs included, so a repository scorer runs there as it would after a single agent.

Merges never stop for a human: edits to separate parts of a file combine, and where two members' edits overlap or touch adjacent lines, or one changed a file the other deleted, the version synced last wins. That rule has a significant limitation: two members that append to the same file between their syncs both add after its old last line, so only the later append survives, and shared append-only files such as notes or logs lose concurrent entries; the loss is recorded, but the member whose entry was lost is not told. Members are advised to keep notes files of their own. A `sync_files` tool syncs mid-turn, which is how background work is shared sooner. Checkouts hold no `.git` of the shared repository, so members work on plain files (a repository a member creates inside is shared as files, its history kept private, though a peer's file arriving at the same path replaces it) and are told either how syncing behaves or only that peers' changes can appear between turns.

Because each change comes out of one member's checkout, the log says who changed which file and at which sync, whatever made the change. Every sync is a swarm event naming the member, the files, their hashes and the repository commits; a step that follows the channel saves the repository's whole history with the sample in the `.eval` log, so what changed can be read from the log too. The mechanism is the same whether members share one sandbox, run as separate Linux users in it, or have sandboxes of their own: the repository lives in the swarm's host process, and changes move as git packs.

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
- Evidence that meets the attribution need, with the repository's whole history kept with the sample by a step that follows the channel.
- An honest statement of what is not shared, not recorded, or can be lost.

Non-goals:

- **Git as a tool for members.** Members do not commit, branch or read the shared repository's history; full git support would be a separate `git` channel that does not look like a filesystem ([Not this design](#not-this-design); decision: Ransom, 2026-12-04).
- **Keeping concurrent appends.** This is a significant limitation of the approach (line merges, the version synced last winning): two members that append to the same file between syncs keep only the later append, so shared notes or logs lose concurrent entries; the loss is recorded (`replaced`, `overwritten`), but the losing member is not told ([Integrating a push](#integrating-a-push)). `union=` stays deferred ([Not this design](#not-this-design)).
- **Bridged members.** A bridged CLI runs its own turns, which the swarm does not see ([Members the channel refuses](#members-the-channel-refuses)).
- **Recording what happens between syncs**, reads, and changes outside the checkout.
- **Containment**, which the topology decides ([swarm-sandbox-isolation.md](swarm-sandbox-isolation.md#security)).
- **Changing the `filesystem` channel**, which stays the default.
- **Designing inspect_ai's per-sample log parts.** This design assumes inspect_ai can write a binary part attached to a sample in an `.eval` log and read it back (decision: Ransom, 2026-12-04).

## Current behaviour

### Channels and the runtime

- `Channel` holds configuration, checks the roster, opens per-run state and gives each member preamble text (`src/inspect_swarm/_channel/_channel.py`); `reach="member"` gives its tools to nested loops a member gives `swarm_tools()`.
- `filesystem()` is an instructions-only channel (`src/inspect_swarm/_channel/filesystem.py`): it tells members to share files in `/shared` and work in `/scratch/<member>`, and records nothing; `_swarm.py` already treats it specially.
- No channel has a hook at a member's start, at its turn boundaries or at its end. The runtime has such points for its own features: users isolation sets up before the controller starts (`setup_isolation()` in `src/inspect_swarm/_isolation.py`, called from `_swarm.py`) and reaps a member's processes inside the member's end, before its result is recorded (`src/inspect_swarm/_member.py`); the member's turn gate (`MemberGate.before_turn()` in `src/inspect_swarm/_seam.py`) runs at every boundary of the member's own loop and returns without an `await` when no callback is registered.
- A member's working directory is the sandbox's own unless users isolation sets it: `member_identity()` (`src/inspect_swarm/_isolation.py`) enters inspect_ai's `sandbox_identity(user, cwd=home, sandbox=...)`, a context-variable scope inherited by tasks started inside it, which gives the built-in tools and relative `exec()`, `read_file()` and `write_file()` calls its `cwd`. `sandbox_identity()` requires a user; inspect_ai has no scope that sets only the working directory.
- A verifier checks each submission and persistent answer while the swarm runs (`_take_verdict()` in `src/inspect_swarm/_controller/_control.py`), so an `artifact` task's verifier reads the environment mid-run. No example or satellite task gives an artifact result a verifier.
- The `local` sandbox resolves an absolute path on the host, shared by every sample, and a relative one under its per-sample temporary directory (`LocalSandboxEnvironment`).
- Bridged members reach only the `messages` and `shared_memory` channels; `swarm()` refuses a bridged member beside any other channel with records (`_check_bus_channels()` in `_swarm.py`).
- Users isolation refuses a home or share whose path, or any directory above it, is a symlink, not owned by root, or writable by group or others (`_CHECKS` in `_isolation.py`). It is not combined with per-member sandboxes.

### Turn boundaries

A boundary comes before each generation of the member's own loop, with no model or tool call of that loop in flight ([swarm-turn-seam.md](swarm-turn-seam.md)); nested loops run inside a turn. A persistent member is held idle at a boundary after each answer ([swarm-persistent-members.md](swarm-persistent-members.md#the-idle-hold)). Background work runs beside the loop and is drained when the agent returns ([swarm-background-members.md](swarm-background-members.md)). A bridged CLI has no boundary, and a final turn has none after it.

### Sandbox topologies and who uses each

- **One shared sandbox**, the default ([Sandboxes, Shared](../docs/sandboxes.qmd#shared)). `examples/shared_sandbox.py` runs `bash()` members there with the `filesystem` channel, as the default user, root in the examples' images.
- **Users isolation** in the shared sandbox ([swarm-sandbox-isolation.md](swarm-sandbox-isolation.md)): each member is `swarm-<member>`, with a private home (`/scratch/{member}` by default) and the shares the eval author lists. Tested in `tests/test_isolation*.py`; no example uses it.
- **A sandbox per member** ([Sandboxes, Per member](../docs/sandboxes.qmd#per-member)). `examples/proof_swarm.py` gives each member a container whose working directory is a `/workspace` volume; its first member's service is the sample's default (`x-default` in `examples/proof_swarm.yaml`), so the sample has no default sandbox apart from a member's.
- **A shared volume** between per-member sandboxes (`filesystem(shared_volume=True)`) and **bridged members** are used in tests only.
- Outside this repository, no task in the satellite checkouts (inspect_evals, inspect_swe, inspect_flow, inspect_scout) builds a swarm.
- **Repository scorers.** inspect_evals' SWE-bench scorer (`swe_bench/scorers.py`) runs in the task's repository after the agent: it stages everything with `git add -A` and logs `git diff --cached <start commit>`, resets the test files with `git checkout <base commit> <files>`, applies the test patch, and runs the tests on the files on disk with the image's in-tree build. It needs the agent's files, the repository's `.git` with its base commit, and the build outputs.

### Git and Inspect's sandbox limits *(spike)*

Checked with git 2.43 on the host, in throwaway scripts:

- `git add -A` through a separate git directory records a nested repository as a gitlink with none of its files. Collecting the file list directly, pruning every `.git`, filtering it with `git check-ignore --stdin` and staging it with `git update-index --add --stdin` stores its files as ordinary files and honours `.gitignore`.
- `git merge-file -p --theirs` on three files, with `git hash-object -w` storing its output, gives the same blob as merging the three blobs by id (`--object-id`, which needs 2.43): edits separated by an unchanged line combine, while overlapping or adjacent ones form one conflict region that takes the third version's lines, so with base `a=0`, `b=0`, a peer's change to `a` and a later change to `b` keep `a=0`, and two concurrent appends keep only the later one. Without `--theirs` its exit code counts the overlaps; on a binary file it refuses. `git merge-tree`, by contrast, detects renames, and at 2.43 neither `-X no-renames` nor `merge.renames=false` turns that off for it.
- `git fsck --strict <tree>` checks the whole object store, not only that tree's objects, even from a temporary store whose alternate is the hub: one bad object already in the hub failed the check of every valid tree.
- Fetching a bundle runs no object checks: a tree with a `.git` entry was accepted, and a later checkout of it failed with `invalid path`. A tree whose regular-file entry names a commit fetched and committed without error, even with `fetch.fsckObjects` on.
- `git index-pack --stdin --fix-thin --strict` on a bundle's pack checks only the incoming objects: it refused a pack whose tree had a `.git` entry (`hasDotgit`) and left none of its objects in the repository, though some refusals (a `.gitmodules` or `.gitattributes` directory) come after the pack is installed and leave its objects readable, and it accepted a valid pack while a bad object sat in the repository. `--strict=gitattributesLineLength=ignore` switches off one special-file content check.
- Checking a tree out into a directory that is a symlink writes into the symlink's target. Below the directory, a forced `read-tree --reset -u` over a symbolic link planted where the tree has a directory or a file replaces the link with a real entry and leaves the link's target untouched.
- Checking out a tree whose file replaces a directory holding a nested `.git` or ignored files deletes them (`read-tree --reset -u` and `reset --hard` alike).
- Inspect's sandbox limits cap a file read from a sandbox at 100 MiB and a command's output at 10 MiB by default (`inspect_ai.util._sandbox.limits`).

### Tests and CI

Tests marked `slow` need Docker and run only with `--runslow` (`tests/conftest.py`); no workflow in `.github/workflows` passes it.

## Design

### At a glance

```python
from inspect_ai.agent import react
from inspect_ai.tool import bash

from inspect_swarm import git_filesystem, leaderless, member, swarm, swarm_tools

solver = swarm(
    members=member(react, args={"tools": [bash(), swarm_tools()]}, count=4),
    controller=leaderless(stop="end"),
    channels=[git_filesystem(path="/workspace")],
)
```

The task's sandbox image has `git`, and the task puts its starting files in `/workspace`. `swarm_tools()` gives members `sync_files`. Each member works in `/scratch/<member>/work`, which starts with those files, and the task's prompt names them by relative paths. When the swarm ends, `/workspace` holds the team's changes over the task's own files. The scorer reads `/workspace`, so every member runs to its end (`stop="end"`), as for any task scored on a shared artifact: under the default stop, a member cancelled mid-edit still makes its `end` sync, which can win over the submitter's files.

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

- **`path`**: a normalised directory in the sample's default sandbox; a relative one resolves against the sandbox's working directory, as Inspect's sandbox calls resolve it, so task setup and the scorer find it by the same path. In the `local` sandbox `path` must be relative and resolve, symbolic links included, inside the per-sample directory. Its content seeds the repository when the swarm starts (an absent directory seeds an empty one), and when the swarm ends it receives the team's change, the paths that differ between the seed and the final tree, with everything else left as the task had it ([The end of the swarm](#the-end-of-the-swarm)).
- **`describe`**: what members are told ([What members are told](#what-members-are-told)).
- **`exclude`**: patterns in `.gitignore` syntax for files that are not synced, applied with the `.gitignore` files in the tree as git applies ignore rules: only to files not already shared ([The repository and the checkouts](#the-repository-and-the-checkouts)).
- **`max_file_size`**: a member's file larger than this is not pushed; each sync's evidence lists the ones it skipped. The cap applies to what a member pushes, not to what a merge produces: a merged file can exceed it and is shared like any other, and a member's later edit to it while it is over the cap is skipped, leaving the shared version unchanged.

Each member's checkout is at a fixed place per topology ([Sandbox topologies](#sandbox-topologies)): `path` itself in a member's own sandbox, and `<home>/work` in a shared sandbox, where `<home>` is users isolation's `home` for the member or, without isolation, `/scratch/<member>`. In the `local` sandbox they are `scratch/<member>/work` under the per-sample directory. The preamble and the `fs_seed` event give each checkout's actual path.

The arguments are plain values, so arms that differ in any are distinct in an eval set. The channel has `reach="member"` and delivers no bus records.

What `git_filesystem()` and `swarm()` refuse at construction, with `ValueError` naming the argument:

- a `path` that is not normalised;
- the channel beside the `filesystem` channel, since both describe members' working files;
- the channel beside the `git` channel ([swarm-git-channel.md](swarm-git-channel.md)), since both put members' working directories at the same places and each keeps a hub of its own;
- the channel beside an `artifact_result()` with a verifier, since the verifier would check `path` during the run, which holds the team's tree only at the end ([Not this design](#not-this-design)); a task scorer run in an attempt loop has the same limit and is not refused ([Compatibility and migration](#compatibility-and-migration));
- a bridged member ([Members the channel refuses](#members-the-channel-refuses));
- a member named `.` or `..`, whose checkout would not be a directory of its own. A member that chooses its own name is refused already, beside any channel but `filesystem` (`_check_chosen_names()` in `_swarm.py`), which suits this channel: its checkout's path would show the name the swarm gave it.

What the swarm refuses when it starts, with `RuntimeError` naming the sandbox or path: no `git` on the host; no `git` in the sample's default sandbox or in a sandbox a member uses; the shared final write's start checks: with a sandbox per member, a default sandbox a member owns or can reach, and, under users isolation, isolation's directory rule on `path` and the directories above it and the scan below it ([The end of the swarm](#the-end-of-the-swarm)); in the `local` sandbox, a `path` that is absolute or resolves, through `..` or a symbolic link, outside the sample's directory; `path` in two sandboxes the channel uses that share backing storage (a volume mounted at `path` in both), since the task's `path` and each member's checkout must be separate (how the start detects it is the implementation's); in a shared sandbox, a resolved `path` that is, contains or lies inside the checkouts' tree (`/scratch` without isolation, the homes' tree under it) or a `rw` share; a `path` that exists and is not a directory; a seed whose transfer is larger than the sandbox's file-read limit (seeds and pushes are read from a sandbox; updates are written to one, under the provider's own write limits); and, under users isolation, an isolated sandbox other than the one holding `path`. Every overlap and protection check compares paths within one resolved sandbox: equal path strings in different sandboxes never overlap.

### The shared hub core

The parts of this design that do not depend on how members' changes are made are one unit with the git channel design, built once for both channels, as the final write is ([The end of the swarm](#the-end-of-the-swarm); decision: Ransom, 2026-12-09); the unit is in `src/inspect_swarm/_git.py`. This design owns their text:

- the hub: a bare repository in the swarm's host process, under the harness's configuration only, whose store holds no refs during the run: its branches (here, its head) are the channel's state, which every transfer takes as given ([The repository and the checkouts](#the-repository-and-the-checkouts));
- pack transfers in both directions through the provider's exec and file calls, bounded by Inspect's sandbox limits, negotiated on ref tips only (decision: Ransom, 2026-12-15); packs rather than bundles, since a bundle needs named refs and cannot be empty (decision: Ransom, 2026-12-18) ([Sandbox topologies](#sandbox-topologies), [Failures](#failures));
- one intake rule: git's strict check of a push's pack as git indexes it (`git index-pack --strict`), in a private directory, so a pack git refuses leaves nothing behind; then the pack moves into the hub's store and the later checks, the refusal of gitlinks and each channel's own, run there. A push those checks refuse leaves unreachable objects in the store, so the hub is saved by reachability (decisions: Ransom, 2026-12-09 and 2026-12-18) ([Integrating a push](#integrating-a-push));
- the checks for `git` on the host and in every sandbox the channel uses, every command in the default sandbox run through Inspect's `privileged_shell`, which finds `git` in the system directories only (decision: Ransom, 2026-12-15), and git that reads no settings, ignore rules or attributes from outside the repository it works in (decision: Ransom, 2026-12-16);
- where members' working directories go in each topology ([Sandbox topologies](#sandbox-topologies));
- the start checks on `path` ([Configuration](#configuration)).

What stays this design's own is the snapshot, the size cap, the commit the hub makes on the member's base, the per-path merge and the update. The intake differs by one setting: this channel turns off git's checks of special files' content ([Integrating a push](#integrating-a-push)), which the git channel keeps, since its clones apply `.gitattributes` (decision: Ransom, 2026-12-18). Whether the two designs also share the step that saves the hub with the sample is decided when that step is built.

### The repository and the checkouts

The repository, the *hub*, is a bare git repository in a temporary directory of the swarm's host process, one per swarm run, owned by the harness and removed when the run ends, after its history is saved ([The end of the swarm](#the-end-of-the-swarm)). Its configuration, attributes and hooks are the harness's; members reach it only through syncs, in every sandboxed topology. The `local` sandbox is the exception: its commands run on the host as the user that owns the hub ([Sandbox topologies](#sandbox-topologies)). Changes reach it and leave it as packs that sandbox commands produce and apply.

Each member has a checkout in the sandbox it works in, and beside it, outside the checkout, a git directory the sync commands use. The checkout holds plain files, with no `.git`. The host records, for each member, its *base*: the hub commit whose tree the checkout holds apart from the member's own changes since. The git directory is a cache the harness rebuilds from the hub and that record whenever it is missing or unusable.

**What is synced.** The hub tracks files, symbolic links and the executable bit, as git does. It does not track empty directories, ownership, other permission bits or timestamps. A snapshot collects the checkout's files itself, pruning every `.git` directory or file at any depth, and skips what `exclude`, the tree's `.gitignore` files and `max_file_size` leave out, and any path a checkout could not hold. As in git, ignore rules apply only to files the member's base does not track: a shared file that comes to match one stays shared, its edits and deletion synced. Only a file that is gone is a deletion: a shared file still present but grown past the cap keeps its shared entry and is listed as skipped. A repository a member creates inside its checkout is shared as files, its `.git` never, so its history stays private (decision: Ransom, 2026-12-04); `.git` cannot be carried, since git refuses to check out a `.git` path and a file-by-file merge would corrupt a repository. Private content (a nested `.git`, ignored or oversized files) is left alone except where an incoming shared path needs its place: then the shared path wins, the private content is deleted, and the evidence lists it (decision: Ransom, 2026-12-04).

**Seeding.** When the swarm runs, before the controller starts and after users isolation's setup, the swarm snapshots `path` in the sample's default sandbox by the same rule as the hub's first commit. As with isolation's setup, the swarm's time cap is derived after seeding, so seeding is not counted against it.

**A member's start.** Before its agent runs, the member's checkout is created if absent and made exactly the hub's current tree (not the seed's, since peers may have synced already): files the head has are written, and every other file a snapshot would collect is removed, whether the seed tracked it or the member's image or volume put it there, so the member's first push holds only its own changes. Private content (`.git`, ignored and oversized files) stays, under the rule above. After the start, every update goes from the member's base to the head and removes only files the base tracked; a file no tree tracked stays unless an incoming path needs its place. Since the hub tracks no ignored files and no files over `max_file_size`, a new checkout in a shared sandbox starts without `path`'s ignored content (a virtualenv, build caches), which the member rebuilds, and without the seed's files over the cap, which `fs_seed` lists as skipped and no member sees; in a member's own sandbox the checkout is `path`, so it keeps the image's private content. This is the member's first sync, trigger `start`.

**The checkout is the member's working directory.** The member wrapper runs the member, for its whole run and in every topology, inside a working-directory scope on its checkout: its built-in tools start there, its relative sandbox calls resolve there, and nested loops, background subagents and tasks started inside inherit it. Under users isolation that is the existing identity scope with `cwd` set to the checkout instead of the home, user and `HOME` unchanged. Elsewhere the member runs as the sandbox's default user, which needs one inspect_ai addition: a scope that sets the working directory for one sandbox without naming a user (`sandbox_identity()` accepting no user, or a sibling), followed by the same tools and calls. Sync commands name their user and use absolute paths, so the scope does not move them. The scope moves only the working directory: an absolute path to `path` (in a prompt, a script, an editable install, a virtualenv) still reaches `path`, which in a shared sandbox is the seed, where nothing syncs it. Tasks in a shared sandbox must name their files relative to the working directory and build environments inside the checkout; the user docs say so.

### When syncs happen

A sync is a push followed by an update: the member's changes go into the hub, then the hub's head comes back into the checkout.

| Trigger | When | Push | Update |
|---|---|---|---|
| `start` | the member starts, before its agent | no | yes |
| `boundary` | every boundary of the member's own loop, the boundary after a persistent member's answer included, before any hold or boundary callback | yes | yes |
| `release` | a boundary at which the member was held (a persistent member's idle hold, an operator's pause, any boundary callback), when the hold ends, if the hub has moved | if the checkout changed | yes |
| `tool` | the member, or a nested loop it gave `swarm_tools()`, calls `sync_files` | yes | yes |
| `end` | the member's agent and background work have ended and, under users isolation, its processes have been reaped | yes | no |

So a member's own loop never generates with peer changes older than its last boundary, and its changes are in the hub before any hold, so peers waiting on a persistent member's answer see its files. A turn with no boundary after it is covered by the `end` sync.

**Guarantees, for every trigger:**

- **One sync per member at a time.** Neither a sync nor the next model call of the member's own loop starts until every sandbox command of an earlier sync has stopped, including one that ran on after its host-side call was cancelled; the hub integrates one push at a time.
- **Accepted pushes are atomic and durable.** The hub's head moves only to a commit whose tree passed the hub's checks; a push not accepted leaves the hub unchanged. Once accepted, the member's base becomes its snapshot commit, so the change survives a failed update and is never pushed again.
- **Every update brings the checkout to the head.** An update overwrites every path that differs between the member's base and the hub's head, and the head becomes the base, so the member's own loop always starts a turn with its peers' latest changes (decision: Ransom, 2026-12-04).
- **Writes during a sync.** Every write made before a push's snapshot is pushed. A write background work makes during the sync to a file the update changes can be lost: overwritten, or, through an open descriptor, written to the replaced file. Other writes during the sync are pushed at the next one (decision: Ransom, 2026-12-04).
- **The member's own loop never generates without its peers' latest changes.** A sync either finishes, its push accepted (or nothing to push) and its update complete, or the own loop does not reach another model call. Only the own loop's next model call and the `sync_files` call that started a sync wait for it, retries included; nothing else does. Both steps are idempotent, so a step that fails (a command error, a timeout, a refused tree, a transfer over the sandbox's limits) is retried at once, a small fixed number of times; if a `start`, `boundary`, `release` or `tool` sync still cannot finish, the member ends `errored`, which ends the sample. The `end` sync is the exception: the member has already ended, so a failed `end` sync keeps the member's own ending, is recorded in its event, and sets `fs_incomplete`; it never fails the sample on its own. A failed push runs no update, so unpublished work is never overwritten. Whenever an update is left unfinished, whether it exhausted its retries or was cancelled because the member is ending, the `end` sync that still runs in the member's teardown pushes nothing, since its snapshot would mix the member's work with the harness's partial writes, and `fs_incomplete` is set.
- **Files arrive byte for byte.** The harness's configuration overrides any `.gitattributes`, so no conversion changes a file between checkouts.
- **Members' identities.** Under users isolation every git command in a checkout runs as the member's user.
- **No sync runs member-controlled code, under users isolation.** Git reads only the harness's configuration, none from the member's home, tree or git directory, so no hook or helper a member planted (`core.fsmonitor`, a filter) runs: each sync command uses a git directory it creates with the harness's configuration and the member's cached objects only as data. So the `end` sync, after reaping, starts no member process. Without isolation members are the default user syncs run as and can replace `git` itself, so the guarantee does not hold there.
- **Time.** A sync's time counts as the member's, like a tool call's. The `end` sync and the final write are shielded from cancellation and bounded by deadlines of their own ([The end of the swarm](#the-end-of-the-swarm)); an `end` sync never replaces the member's own ending.

Each mechanism is small: a hook in the member's gate that runs at every boundary of its own loop, calls in the member wrapper beside reaping, a per-member lock and a hub lock, the host's record of each member's base, a bounded retry, and a per-command git directory.

### Integrating a push

The hub reads only the tree from the member's bundle, and checks each push before anything in it becomes reachable (decision: Ransom, 2026-12-09):

- the objects the push brings pass git's strict checks as git indexes the push's pack (`git index-pack --strict`, in a private directory before the pack enters the hub's store), which check only the incoming objects, never the hub's accumulated history: every object well formed, every object it names present, and no `.git`, `.` or `..` entry, so one bad path cannot break every peer's update. Git's checks of special files' content (`.gitattributes` or `.gitmodules` syntax, such as an attributes line over 2 KiB) are off: here those are ordinary shared files, since attributes are overridden and gitlinks refused;
- the tree holds no gitlink;
- no file the snapshot adds or changes against the base is over `max_file_size`, read from git's object headers without reading content (`git cat-file --batch-check`), since a member can craft the pack its sandbox sends. Files over the cap that the hub's own merges produced and the member left unchanged stay valid.

A push the strict check refuses leaves none of its objects in the hub, since its pack enters the store only once the check passes. A push refused by the later gitlink or size check leaves its unpacked objects in the hub's store, unreachable: they never enter a hub commit, the saved bundle or a peer's update, and later pushes' checks never read them. So nothing from a refused push becomes reachable or affects a later push, and each check's cost follows the push, not the run. Bounding the resources the unpack itself uses (memory, disk, time on a crafted pack) is the implementation's. A refused tree or an unreadable pack fails the attempt; the retry rebuilds the member's git directory first. The hub then makes the snapshot commit itself on the base it recorded for the member, authored by the member and naming the sync, so a change to the member's git directory cannot change what a push is based on.

**The intake's threat scope.** These checks cover what an honest snapshot of a real checkout could get wrong: git's own object check, which also refuses paths a checkout cannot hold, gitlinks, and files over the cap. A member that hand-crafts git objects, by replacing or bypassing the sandbox's `git`, can produce trees no filesystem would (a file entry naming a commit, or a symbolic link with an empty, over-long or NUL-bearing target, for instance); that is outside the design, and the intake adds no rule per kind of object (decision: Ransom, 2026-12-07). The worst such a push can do is fail loudly: if it leaves a head no checkout can hold, the update that follows it in the same sync fails, ending that member `errored` and the sample, or, for an `end` sync, the final write fails and the sample errors, with the failure in `fs_final`; either way the push is recorded and attributed in its `sync` event. It cannot silently change another member's files.

When the hub's head is still the member's base, the snapshot commit becomes the head. Otherwise the hub merges it into the head over the base, as a merge commit, deciding each path on its own by comparing its entry (content and mode) in the base, the head and the snapshot. The merge never fails and never leaves conflict markers:

- a path only one side changed since the base takes that side's entry, or its absence;
- a path both sides changed to the same entry keeps it;
- a text file both sides changed is merged by regions with `git merge-file --theirs` over the base's version (empty when both added it), on temporary files in the hub's own directory, with the result stored as a blob: edits separated by an unchanged line combine, and where they overlap or touch adjacent lines they form one conflict region, in which the snapshot's version wins whole, so a peer's edit to a line next to one the snapshot changed is undone; the snapshot's mode wins;
- every other path both sides changed (a binary file, a symbolic link, a file one side deleted or replaced with another kind of entry) takes the snapshot's entry, or its absence;
- where the result would hold a file at a path and other files below it, the side the snapshot holds there, its file or its directory, wins, and the other is removed.

That is "the version synced last wins", applied at the level of conflict regions inside a text file and of whole paths elsewhere (decision: Ransom, 2026-12-04). By construction no change the snapshot makes is lost, and a peer's change the snapshot did not touch, a deletion included, stands, except a line edit inside one of the snapshot's conflict regions. Renames are not detected: a rename is a deletion and an addition, so an edit does not follow a peer's rename. If a peer renames `utils.py` to `helpers.py` while the member edits `utils.py`, both files exist afterwards, the edit only in `utils.py` (decision: Ransom, 2026-12-07). The same pass yields the evidence: every shared path where the snapshot replaced a peer's change since the member's base (a whole entry, a text file whose line merge had overlapping edits, every file under a replaced directory), with the peers' names. The rules are the hub's own, over git's tree and blob plumbing; git's line merge does the work inside a file.

**A significant limitation: concurrent appends.** Two members that append to the same file between their syncs both insert after the base's last line, so the line merge sees overlapping edits and the later sync's lines win: the earlier append is lost. Shared append-only files, such as notes or logs, lose concurrent entries this way. The loss is recorded (the winning push's `replaced`, the losing member's `overwritten`), but the member whose append was lost is not told which file lost it. Members are told to keep notes files of their own, or to sync just before appending to a shared one, since what loses an entry is how old the member's copy was when it appended ([What members are told](#what-members-are-told)); a `union=` argument for append-only files stays deferred ([Not this design](#not-this-design); decisions: Ransom, 2026-12-04 and 2026-12-09).

### What members are told

The channel's paragraph in each member's preamble names the member's checkout. The user docs own its exact text; it is a fixed template whose only variables are the checkout's path and `max_file_size`. Telling members more or less is a treatment, so `describe` is an argument and part of the arm (decision: Ransom, 2026-12-04).

- **`describe="sync"`** (the default) says that the checkout is the member's own copy of the team's files; that before each of its turns its changes are shared and the others' latest changes are brought in; that where it and another member changed the same or adjacent lines since its last sync, the version synced last of that whole passage is kept; that when two members append to the same file between syncs only the later append is kept, so it should keep a notes file of its own (for example `notes/<member>.md`), or call `sync_files` just before appending to a shared one, in the same batch of tool calls; that renames are not tracked, so an edit to a file a peer renamed keeps the old file alongside the new one; that changes made during a turn, by it or by processes it left running, are shared at its next turn or at once with `sync_files`; that a write its running processes make while a sync is bringing in changes to the same file can be lost; that a peer's file or directory arriving where it keeps an unshared `.git`, ignored or oversized file replaces that file; and that empty directories, `.git` directories, files over the size limit and new files matching an ignore rule are not shared, while a file already shared keeps syncing even after an ignore rule comes to match it. The member gets the `sync_files` tool.
- **`describe="directory"`** says only that the checkout is the member's working directory and that the other members work on the same files, so files can change between its turns. No tool, no mention of syncing or git.

Neither mentions the shared repository's history, and the checkout holds no `.git` of it. In a member's own sandbox, where the checkout is `path`, a task repository's `.git` that the image put there stays during the run, never synced, so that member alone can read and change its history; the scorer reads the default sandbox's `path`, a separate one.

**`sync_files`** takes no arguments and runs serially: it completes before any later tool call in the same batch starts, so a member can sync just before appending. It runs a `tool` sync and returns one line of counts (files sent and received, from which members, changes replaced either way), never paths or content; a sync it cannot finish ends the member, as at a boundary.

### Background work

A member's background work (deepagent's background subagents, processes it left running) shares its checkout and is synced as the member's at its next sync of any trigger: the member's next boundary, or sooner when any of its loops calls `sync_files`. Background subagents given `swarm_tools()` get `sync_files` (the channel's reach is `member`). The boundary guarantees are the own loop's: nested loops and background work are not held at a boundary and run on through any sync, so their writes during it have only the weaker guarantee above, and a sync started by any loop's `sync_files` can change files under other running work, a foreground tool call included. Syncs do not hold the member, so a boundary callback's refusal of background work does not apply to them.

Under users isolation, processes a member leaves running are reaped before its `end` sync. Without isolation nothing stops them, nor a foreground command orphaned when its member is cancelled: what they write in a checkout after its `end` sync reaches no one, and what they write into `path`, where they can reach it, reaches the scorer unrecorded ([The end of the swarm](#the-end-of-the-swarm)).

### Sandbox topologies

The mechanism is the same everywhere: packs move between the host and each sandbox through the provider's exec and file calls, and Inspect's sandbox limits bound each transfer.

- **Shared sandbox.** Each checkout is `/scratch/<member>/work`. Members are the default user, so a member can still write into a peer's checkout: the channel keeps members apart by convention, as the `filesystem` channel does.
- **Users isolation.** Each checkout is `<home>/work`, the member's working directory in place of its home, with its git directory in the home, created and synced as the member, so with `peers="none"` only the member (and root) can change it. `path` and everything below it belong to root, so members cannot write there, and the shared final write runs as root ([The end of the swarm](#the-end-of-the-swarm)).
- **A sandbox per member.** Each checkout is `path` in the member's own sandbox, so a member works where the image put the task's files, and separate sandboxes' checkouts share a path without sharing storage. Sharing needs no volume. The sample's default sandbox, whose `path` seeds the hub and receives the team's change, is a service of its own from the same image, used by no member: the shared final write refuses a default that a member owns (`x-default` on a member's service, as in `examples/proof_swarm.yaml`) or can reach (`visible_sandboxes`), so `path` is never a member's checkout and a member's unsynced files (`.git`, ignored, oversized) never reach the scorer. The cost is one more container per sample (decision: Ransom, 2026-12-09).
- **`local`.** Works without isolation, with `path` and the checkouts relative, under the sandbox's per-sample directory, so concurrent samples never share them; the non-Docker tests use it. Members' commands run on the host as the user that owns the hub, so a member can write the hub directly, bypassing its checks and forging authorship in its history and the saved bundle. `local` runs therefore need trusted members; attribution there is as good as the members' good behaviour.

### Members the channel refuses

- **Bridged members** (declared, or in the `inspect_swe/` namespace), at construction: their CLI has no boundary the swarm sees, and `swarm_bridged_tools()` cannot serve `sync_files` (decision: Ransom, 2026-12-04). A custom agent with no boundaries is accepted because it can call `sync_files` at points it chooses; a bridged CLI could be synced only at its model requests, which are not quiet points (its subagents may be mid-edit).
- **Members that choose their names**, refused already beside any channel but `filesystem` ([Configuration](#configuration)).

Every other member shape is supported; a custom agent that opens no agent channel syncs only at its start, its end and through `sync_files`.

### The end of the swarm

**The final write is shared with the git channel.** Once members have settled, and before the final step where there is one, `path` in the sample's default sandbox receives the team's change: the paths where the hub's final tree differs from the seed's. The final write and its start checks are one unit, specified in [the git channel design's The end of the swarm](swarm-git-channel.md#the-end-of-the-swarm) and built once for both channels, in `src/inspect_swarm/_git.py` (decision: Ransom, 2026-12-09). That unit is:

- the files-only write, from a git directory of the harness's own, which leaves `path`'s `.git`, ignored files, build outputs, untracked files and the files the team did not change as the task had them, so a repository scorer stages the team's change in `path` as it would a single agent's;
- the write replacing, never following, whatever entry is in its way, as root under users isolation, with isolation's directory rule applied at the start to `path` and every directory above it, and a scan refusing any entry below `path` a member could write;
- with a sandbox per member, the refusal at the start of a default sandbox that a member owns or can reach;
- each file written with its committed bytes, no line-ending, encoding or `ident` conversion applied (decision: Ransom, 2026-12-15);
- the write on every exit of a started run, an unfinished reap included, shielded from cancellation and bounded by a deadline of its own;
- a failed write as the sample's error.

Its limits hold here unchanged: a new file at a path `path`'s own ignore rules match is on disk but not in a `git add -A` patch, and in a shared sandbox without isolation a file a member, or a sandbox process that outlives its call, writes directly into `path` stays wherever the team's change does not touch it (decisions: Ransom, 2026-12-07 and 2026-12-09), as do the limits the git channel design records for the shared write: its deadline bounds the call, not the processes it started, its shield covers AnyIO cancellation only, its scratch cleanup is best effort, a result file replaces a directory whole, and it refuses a result path that matches another under Unicode case folding or normalisation (decisions: Ransom, 2026-12-14 to 2026-12-18).

What this channel adds to the unit is its own:

- **After the `end` syncs.** Whichever way a started run ends, each started member's `end` sync runs in its teardown beside reaping, shielded and bounded as the write is, and the write follows once every started member has ended, its `end` sync run and, under users isolation, its reap ended. A member the controller never started (one `escalate` leaves `pending`) has no checkout, `end` sync or reap, and neither delays the write nor sets `fs_incomplete`. Each member's checkout is left as its `end` sync left it, its last view, for per-member artifacts. `path` is never a checkout: in a shared sandbox the checkouts lie outside it, and with a sandbox per member the default sandbox is no member's.
- **`fs_incomplete`.** An `end` sync that fails or cannot finish, its deadline included, sets `fs_incomplete` ([Failures](#failures)); the write still runs, from the hub's tree as it stands. Both outcomes are in the swarm's result record, which the swarm writes on every exit.
- **Its own names.** The write's outcome is the `fs_final` event, and `SwarmResultRecord` gains `fs_seed_commit` and `fs_final_commit`, both `None` without the channel: the seed and the hub's final head, whose difference the write applies; `path`'s repository holds neither. The git channel's names (`git_final`, its record fields) stay separate.

**The hub's history is saved with the sample**, as a step of its own after the channel, which does not wait for it (decision: Ransom, 2026-12-09). After the final write, whichever way the swarm ends, the hub's full history is saved as one git bundle in a per-sample part of the `.eval` log, through an inspect_ai API for binary sample parts that this design assumes (decision: Ransom, 2026-12-04), and read back from the log after the run. A `.json` log gets no bundle. A failure to save is recorded in `fs_final` and does not fail the sample. Before that step, a log records each change's writer, sync, paths and blob hashes, and `path` holds the task's files with the team's change applied; reading earlier file content from the log arrives with the saved-history step.

The same step adds `swarm_diff()`, for analysis and for re-scoring an `.eval` log; scorers in the sample's own run read `path` instead (decision: Ransom, 2026-12-09):

```python
# src/inspect_swarm/_gitfs.py, exported from inspect_swarm
def swarm_diff(source: TaskState | EvalSample) -> bytes | None:
    ...
```

It returns the change from `fs_seed_commit`'s tree to `fs_final_commit`'s as a git binary diff, as raw bytes, never decoded, with paths relative to `path`, read from the history saved in the sample's `.eval` log: an `EvalSample` read back, or the scored sample when a log is re-scored. It returns `None` when the swarm the record names had no `git_filesystem` channel, and raises `ValueError` when no saved history is available (during the sample's own run, a `.json` log, a failed save).

### Failures

- **A push or an update that fails** after its retries ends the member `errored` (above), except in the `end` sync, which keeps the member's own ending and sets `fs_incomplete`; with an error naming the step and its cause; each attempt is recorded. A retry rebuilds the member's git directory from the hub first when it is missing or unusable.
- **A file that cannot be synced** (over `max_file_size`, or a name a checkout could not hold) is skipped and listed; it stays in the member's checkout, and the shared version, if any, is unchanged.
- **A transfer over the sandbox's limits** (a push whose pack is larger than a file read from the sandbox allows, or an update the provider refuses to write) cannot succeed on retry, so it ends the member at once (in the `end` sync, it sets `fs_incomplete` instead). The limit is on the pack as a whole, not per file: thousands of small files changed in one sync (an unignored dependency, cache or build directory) reach it as readily as a few large ones. The docs name the limit and say to ignore such directories with `exclude` or `.gitignore`.
- **A final write that fails** is the sample's error, whichever way the run ended, as the shared final write specifies ([The end of the swarm](#the-end-of-the-swarm)); `fs_final` records it. Saving the history stays best effort.
- **The record.** `SwarmResultRecord.fs_incomplete` is `True` when, and only when, the hub's final tree may lack a member's changes: a member's `end` sync failed, timed out or could not finish before the hub accepted its push, or pushed nothing after an unfinished update; a member that never started makes nothing incomplete. It is `None` without the channel. `SwarmMetrics.fs_complete` is the matching harness-validity check.

### Evidence

`SwarmEvent`s of kind `sync`, written in the member's span with `member` set and `data["version"] = 1` ([swarm-event-types.md](swarm-event-types.md)), one per sync, and one each of kinds `fs_seed` and `fs_final`, with no member. A `sync` event carries:

- the trigger, the outcome of the push (`accepted`, `unchanged`, `error` with the error's type, `refused`, `timeout`) and of the update (`ok` with its retries, `failed`, `none`), the time and the seconds taken;
- the push's id (`g-<n>`, numbered across the run), or none when nothing changed;
- `commit`, the hub commit holding the member's snapshot; `merged`, the hub head once the push was integrated (the snapshot itself, or the merge commit), recorded whenever the hub accepted the push, whatever happens to the update; and `head`, the hub commit the update brought the checkout to (its new base), when it finished. An analysis can check out the member's own tree, the team's tree after the push, or the member's view after the update from the saved bundle;
- each changed path, with its change (`added`, `modified`, `deleted`), size and blob hash, but no content: the saved bundle is the one record of content, read at the commit the event names;
- the paths skipped for size, and `deleted_private`: the nested `.git`, ignored or oversized entries the update deleted because an incoming path needed their place; a `start` sync also lists the unshared files it removed;
- `replaced`: paths where this push replaced peers' changes, with the peers;
- `received`: the pushes the update brought into the checkout, by id and member, and the number of paths it changed.

`fs_seed` carries the seed commit, the paths skipped and each checkout's path; `fs_final` carries the final head, the final write's outcome (`ok`, or `error` with its message), the numbers of files it wrote and deleted, the untracked entries it removed because a file of the final tree needed their place, and, once the history is saved, the bundle's outcome (`saved` with its size, `unsupported` for a `.json` log, or `error`). In the bundle, every snapshot commit is authored by its member and names its push id, so the history stands on its own as well as through the events.

Paths are JSON strings in event data, never rendered as Markdown. The user docs own the field list.

The metrics add per member `syncs`, `sync_retries` (failed attempts a retry recovered), `files_pushed`, `replaced` (paths where its push won over a peer's) and `overwritten` (its own changes a later push replaced), each defaulting to 0 so earlier metrics load.

### How this meets the attribution need

- **Who**: the member whose checkout the change came out of, resting on convention in a shared sandbox, on file permissions under users isolation, and on the sandbox with per-member sandboxes.
- **What**: each change, whatever made it: a tool call, a redirect, a script, a background process. The event names the paths and blob hashes; the content is readable from the log once the saved-history step lands, in the saved bundle at the commit the event names.
- **When**: the sync that carried it, so within the interval since the member's previous sync, usually one turn.
- **Dropped**, against a watcher polling every second: intermediate versions and short-lived files within a sync interval, writes a sync overwrote, changes outside the checkouts, ignored and oversized files, nested repositories' histories, and timing finer than a turn. Swarms without this channel get no file record, and `.json` logs, with no bundle, get no content, only the events' paths and hashes. Neither tracks reads.

## Alternatives considered

**Making `path` exactly the final tree, with no `.git`**, and `swarm_diff()` as a scorer's route to the diff (decisions: Ransom, 2026-12-07; replaced by Ransom's decision of 2026-12-09). Every file the scorer found would have come through a sync, and nothing below `path` needed checking. Replaced: repository scorers such as SWE-bench's need the task's `.git` with its base commit and the image's in-tree build outputs, and would have had to be rewritten around `swarm_diff()`; the files-only write lets them run unchanged, as the git channel design's does. The costs are the exact-tree guarantee, the refusal of a member's own default sandbox, and the scan below `path` under isolation.

**A final write of this channel's own**, specified and built beside the git channel's. Rejected: two copies of the same write and of its isolation checks would drift (decision: Ransom, 2026-12-09), and the shared write gives both channels committed bytes (decision: Ransom, 2026-12-15). The write's own alternatives (writing through `path`'s own repository, letting the default sandbox be a member's own) are recorded with it ([the git channel design's Alternatives considered](swarm-git-channel.md#alternatives-considered)). **Scoring a part-written `path` with a flag** instead of erroring the sample. Rejected: a half-written `path` could be scored as a success (decision: Ransom, 2026-12-09).

**Skipping the final write after an unfinished reap** (decision: Ransom, 2026-12-07; replaced by Ransom's decision of 2026-12-09). Its premise, that a surviving process could write below `path`, went with the scan below `path`; skipping would score the seed and discard the team's result when one reap times out.

**A passive filesystem audit** (a watcher streaming changes every second). In a shared sandbox it cannot name the writer, and it needs long-lived processes a member can kill. Replaced by this design (decision: Ransom, 2026-12-04).

**A hub in a sandbox.** No `git` needed on the host. Rejected: in a shared sandbox without isolation members are the default user there and could rewrite the hub, and with a sandbox per member changes would still cross sandboxes through the host.

**A checkout with `.git` and a shared remote.** Gives members git for free. Rejected: every git command a member runs races the harness's syncs, and members would track work through history, which Ransom asked to avoid.

**An all-or-nothing update**, writing nothing when the member changed a file it would write. Rejected: a member would start turns without its peers' latest changes (decision: Ransom, 2026-12-04).

**Skipping, per path, files the member changed since its snapshot.** Rejected: the member's next push silently reverts the peer edit it never received.

**Pushes as bus records.** Rejected: a push is the harness's act, not a member's message, so storm controls and refusals make no sense for it.

**A quarantine checked with `git fsck --strict`** (decision: Ransom, 2026-12-07; replaced by Ransom's decision of 2026-12-09). The bundle would be fetched into a temporary store reading the hub's objects and promoted only on acceptance. Replaced: `fsck` there still scans the hub's whole store, so one bad object in the hub would fail every later push, while the strict unpack meets both aims (a refused push affects no later one; the check covers only the push) without the store, its promotion or its cleanup.

**A host git floor of 2.43**, for `merge-file --object-id` (decision: Ransom, 2026-12-04; replaced by Ransom's decision of 2026-12-09). Its first reason, `merge-tree`, went with the per-path merge, and merging temporary files gives the same blob, so the floor would only refuse older hosts.

**Git's whole-tree merge** (`merge-tree --write-tree -X theirs`). Edits would follow a peer's rename. Rejected: its rename detection cannot be turned off at 2.43 and can move or swallow a file the snapshot changed, so the hub needed a directory-rename setting, a repair that put the snapshot's file back, a second plain pass to learn what was replaced, and translation of git's synthetic conflict names; the per-path rule needs none of them (decision: Ransom, 2026-12-07).

**Whole-file last-sync-wins.** Rejected: members editing different functions of one file would lose work at every overlap of their sync intervals.

**A `checkout=` argument.** Rejected: no task needs another place, and it needs placeholder, overlap and ownership checks of its own.

**A lifecycle API on `Channel`**, so third-party channels could do the same. Rejected for now: one channel needs it, and the hooks' ordering with reaping, holds and stops is the runtime's.

## Compatibility and migration

- **inspect_swarm.** A new channel and, with the saved history, `swarm_diff()`, and their exports; nothing changes for swarms without it. New `SwarmResultRecord` and metrics fields default to `None` and 0, so earlier records and metrics load.
- **Eval logs.** New `SwarmEvent` kinds `sync`, `fs_seed` and `fs_final`, needing no schema or viewer change; `.eval` logs gain a per-sample part holding the hub's bundle.
- **inspect_ai.** The channel needs a working-directory scope that names no user; the `inspect-ai` floor rises to the release that provides it, and the channel waits for it. Saving the history needs an API for a binary part attached to a sample, which this design assumes, read back from an `.eval` log after the run, a re-scored sample's included; it need not be readable during the sample's own run, and the channel does not wait for it (decision: Ransom, 2026-12-09). Users isolation without this channel is unchanged: its members still start in their homes.
- **Tasks and images.** Every sandbox the channel uses needs `git`, as does the host; the user docs name the oldest version the implementation tests. At the end of the swarm `path` holds the team's files wherever the team changed the seed, and its `.git`, ignored files and build outputs are as the task had them, so a repository scorer stages the change itself, as for a single agent; a new file at a path `path`'s ignore rules match is on disk but not in a `git add -A` patch. With a sandbox per member, the default sandbox is a service no member uses. Under users isolation `path`, the directories above it and everything below it meet the shared final write's ownership rules ([The end of the swarm](#the-end-of-the-swarm)). Tasks in a shared sandbox name files by relative paths ([The repository and the checkouts](#the-repository-and-the-checkouts)). A task scorer run during the swarm, inside an attempt loop (`react(attempts=...)`), runs as Inspect's own sandbox operation (`score()` wraps it in `framework_sandbox_operation()`), outside the member's working-directory scope but inside its sandbox selection (`_member_sandboxes()` in `_member.py`), and it may change what it reads, as SWE-bench's scorer stages files, resets test files and applies a test patch. In a shared sandbox it reads the task's `path`, which before the final write holds the seed, not the member's checkout; a change it makes there stays wherever the team's change does not touch it. With a sandbox per member it reads the member's own `path`, which is the member's live checkout, so its changes are the member's: the next snapshot pushes them to the hub and peers, attributed to the member, test resets and patches included. Such tasks check the intended checkout explicitly, or score only after the swarm.
- **Providers.** Docker and `local`. On inspect_k8s_sandbox, file calls take no user, so under users isolation the member-side transfers must go through exec; the implementation settles which calls it uses, and the start refuses a provider it cannot drive.

## Security

**Untrusted input that reaches the new code**, all of it written by members, whose tools run model output:

- **File names and content in a checkout.** They reach the host only inside a pack, from which the hub reads one tree with the harness's configuration (no hooks, no attributes from the tree, no filters or merge drivers but git's built-in ones) and refuses a push that fails git's strict object check (which also refuses paths a checkout cannot hold), holds a gitlink, or adds or changes a file over `max_file_size`, all checked before any of its objects become reachable or reach a peer; a push the later checks refuse leaves unreachable objects in the hub's store, which nothing reads. Hand-crafted objects beyond those checks are outside the design and fail the sample loudly rather than being refused at intake ([Integrating a push](#integrating-a-push)). The shared intake is bounded by the file-read limit on the transfer and a timeout on each host git command, with no memory or scratch-space cap ([the git channel design's Security](swarm-git-channel.md#security); decision: Ransom, 2026-12-14). Merging runs in the bare hub; nothing is checked out on the host. The one exception is the text merge, which writes the three versions of a file both sides changed to temporary files in the hub's own directory, under names the harness chooses, and removes them.
- **A member's git directory.** The member can change it (it is the member's in every topology, or every member's when all are root). The harness takes only the tree from the pack a sync command produces as the member, bases the commit on the base it recorded, and rebuilds the directory when it is unusable. Under users isolation, hooks and configuration a member plants there are never read ([When syncs happen](#when-syncs-happen)). A nested repository's `.git` is never synced, so its hooks and configuration never reach a peer.
- **`.gitattributes` and `.gitignore` in the tree.** Attributes are overridden so that no conversion applies; ignore files only decide what is not synced, which the member could decide by deleting files.
- **The final write** is the shared unit's, with that unit's guarantees ([the git channel design's Security](swarm-git-channel.md#security)): it reads nothing from `path`'s `.git`, runs no hook or filter, and replaces rather than follows whatever is in its way, under users isolation as root in a `path` no member can write or redirect. It writes committed bytes, so no conversion runs ([The end of the swarm](#the-end-of-the-swarm)).
- **The saved bundle** holds only hub commits, whose trees passed the hub's checks, and no hooks or configuration; checking one out is as safe as checking out the members' files, within the intake's threat scope ([Integrating a push](#integrating-a-push)).
- **Evidence.** Paths are recorded as JSON strings, and no content; `sync_files` returns counts and member names, never paths or content, so a peer's file names reach a model only by reading the checkout.

**What it does not guarantee.** In the `local` sandbox the hub, its checks and its history are within members' reach, so none of the guarantees above hold against a member that reaches past its checkout. In a shared sandbox without isolation a member can write into a peer's checkout, and that change is attributed to the checkout's owner. In a shared sandbox without isolation a member can write into `path` during the run, and a sandbox process that outlives its call, detached or orphaned by a member's cancellation, can change it after the final write; a file written there stays wherever the team's change does not touch its path, and a scorer that stages files includes it, unrecorded ([The end of the swarm](#the-end-of-the-swarm)). A file a peer will run (a test, a build script) runs in the peer's identity once synced, as with any shared tree ([swarm-sandbox-isolation.md, Security](swarm-sandbox-isolation.md#security)).

## Test environment

The sync engine, the runtime hooks and the saved bundle are tested without Docker, with the `local` sandbox and `git` on the host, which the CI runners have. The tests that need Docker (users isolation's identities, permissions and the root final write over links planted below `path`, the scan below `path`, a task repository's `.git` kept through the write, per-member sandboxes, a seed from an image) are marked `slow` and skipped in CI, as the existing Docker tests are; no new job and no secret. No test needs a model provider.

## Implementation plan

1. **The hub and the sync engine**, for the shared sandbox and `local`, reusing the shared hub core ([The shared hub core](#the-shared-hub-core)) in `src/inspect_swarm/_git.py`. Host git check, seeding, member start, snapshot (the file list, pruning `.git`, ignore rules and size cap), the intake (the strict unpack, the gitlink and size checks), the per-path merge with `git merge-file` and the replaced-paths list, update with its bounded retry, deleting blocking private content, the host's base record, the per-command git directory with the harness's configuration, rebuild, the shared final write's shared-sandbox part (`final_write()` in `src/inspect_swarm/_git.py`), and the per-member and hub locks, driving the `local` sandbox. Files: `src/inspect_swarm/_gitfs.py`, `tests/test_git_filesystem.py`.
2. **The channel and the runtime hooks.** `git_filesystem()`, its construction checks and refusals in `swarm()`, the preamble text for both `describe` values, `sync_files`, seeding after isolation's setup with the time cap derived after it, the member wrapper's working-directory scope on the checkout (inspect_ai's user-less scope), its `start` and `end` syncs (the `end` sync after reaping), the gate's `boundary` and `release` syncs, an update's failure as a member error, the end-of-run work on every exit of a started run (the `end` syncs and the final write, shielded and bounded), a failed final write as the sample's error, the refusal beside the `git` channel, and, until step 5 lands, a refusal at the start of users isolation and of `member(sandbox=...)`, so no untested root write ships; raise the `inspect-ai` floor to the release with the user-less working-directory scope. Files: `pyproject.toml`, `uv.lock`, `src/inspect_swarm/_channel/git_filesystem.py`, `src/inspect_swarm/_swarm.py`, `src/inspect_swarm/_member.py`, `src/inspect_swarm/_seam.py`, `src/inspect_swarm/__init__.py`, `tests/test_git_filesystem.py`.
3. **Evidence, metrics and the record.** The `sync`, `fs_seed` and `fs_final` events (the implementation bounds a `sync` event's path list, which the design leaves unbounded), the metrics fields, `fs_incomplete`, `fs_seed_commit`, `fs_final_commit` and `fs_complete`, in the record written on every exit. The channel ships with this step. Files: `src/inspect_swarm/_evidence.py`, `src/inspect_swarm/_metrics.py`, `src/inspect_swarm/_record.py`, tests.
4. **The saved history and `swarm_diff()`.** Saving the hub's history in a per-sample part of `.eval` logs, `fs_final`'s bundle outcome, and `swarm_diff()`, once inspect_ai's binary-part API is released; raise the `inspect-ai` floor to that release. Files: `src/inspect_swarm/_gitfs.py`, `pyproject.toml`, `uv.lock`, tests.
5. **Users isolation and per-member sandboxes under Docker**, lifting step 2's refusals. The checkout as the identity scope's `cwd` and syncs as the member under isolation; checkouts and transfers in members' own sandboxes; and the shared final write's parts for these topologies, unless the git channel has built them: the root write, isolation's directory rule on `path` and the directories above it, the scan below `path`, and, with a sandbox per member, the refusal of a default sandbox a member owns or can reach and of `path` storage shared between sandboxes. Slow tests with a compose file under `tests/git_filesystem/`. It does not depend on step 4. Files: `src/inspect_swarm/_gitfs.py`, `src/inspect_swarm/_channel/git_filesystem.py`, `src/inspect_swarm/_member.py`, `src/inspect_swarm/_isolation.py`, `src/inspect_swarm/_swarm.py`, `tests/test_git_filesystem_docker.py`.
6. **Docs and an example.** A `git_filesystem` section in `docs/channels.qmd` (configuration, what members are told, what is not shared, which writes a sync can lose, and the per-sync transfer limit with its small-file case), the evidence, metrics, bundle and `swarm_diff()` in `docs/analysis.qmd`, with what a scorer finds in `path`, the topology notes in `docs/sandboxes.qmd` and `docs/isolation.qmd`, the new kinds in [swarm-event-types.md](swarm-event-types.md), and `examples/git_filesystem.py` as `examples/shared_sandbox.py` with the channel, `swarm_tools()`, an image with `git`, and a prompt naming its script by a relative path in place of `/shared/wordcount.py`.

## Open questions

- **Should this channel's seeding refuse a seed holding two paths that match under Unicode case folding or normalisation, as the git channel's does?**
  What I found: the shared final write refuses a result path that matches another path of the seed or the result under full Unicode case folding or canonical normalisation, and relies on seeding to keep such pairs out of the seed (`final_write()` and `seed_hub()` in `src/inspect_swarm/_git.py`). This design's seeding has no such refusal, so a seed holding a pair would fail the final write at the end of every run.
  Options: (a) refuse such a seed at the start, naming both paths, with the check the git channel's seeding uses; (b) leave the seed as it is, and let the final write fail at the end of the run.
  Recommendation: (a), one start refusal from existing code, failing before the run rather than after it.
  Confidence: high

Ransom's decisions of 2026-12-04 are recorded where they apply: what members are told, the conflict rule, bridged members, replacing the audit design, the host git requirement (its 2.43 floor replaced on 2026-12-09), the overwriting update, nested repositories, the saved bundle as the one record of content, retrying a failed update in place, refusing artifact verifiers, and incoming paths winning over private content; and of 2026-12-09: the files-only final write, which replaces the exact final tree of 2026-12-07, the final write after an unfinished reap, which replaces the skip of 2026-12-07, a failed final write as the sample's error, the refusal of a member's own or visible default sandbox, `swarm_diff()` moving to the saved history, calling out concurrent appends as a significant limitation, the strict unpack in place of the quarantine of 2026-12-07, dropping the host git floor, one final write shared with the git channel design, a hub core shared with it whose text this design owns, and building the shared sandbox before users isolation and per-member sandboxes.

## Not this design

- **Full git support for members**, as a separate `git` channel that does not look like a filesystem.
- **A checked update**, if the window in which a sync can lose a background write needs closing: when git refuses an update because the member changed a file it would write, push and update once more, then overwrite, recording any path overwritten that way.
- **A `union=` argument** naming append-only files whose concurrent appends both survive, if the `replaced` and `overwritten` evidence shows appends being lost. Union is unsafe on any file that is not append-only: on overlapping edits it keeps both sides, and the overwrite evidence records nothing.
- **Edits that follow a peer's rename**, if stray old files after a refactor prove costly: rename detection limited to the paths both sides changed.
- **Syncing bridged members at their CLI's model requests**, through a new inspect_ai hook in the bridge.
- **Critical-path links through the filesystem.** A `received` push is a dependency of the member's later work; the swarm's critical path could link it as it links board reads.
- **`swarm_wait` on peers' pushes**, so a member can wait for a file to change.
- **A cap on the saved bundle.**
- **In-loop verification of an artifact** ("stop when the tests pass"): writing the team's tree to `path`, or a verifier reading a hub commit, before each in-loop verdict.
- **Inline content or diffs in `sync` events**, for reading changes in the viewer without a git step.
- **Giving each checkout the seed's `.git` history** in a shared sandbox, so `git diff` against the task's base works inside a checkout.
- **A lifecycle API for third-party channels** ([Alternatives considered](#alternatives-considered)).
- **Combining with the `filesystem` channel or a shared volume**, if a task needs both a synced tree and a live shared directory.
