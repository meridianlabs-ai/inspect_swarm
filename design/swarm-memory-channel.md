# Inspect Swarm: the shared-memory channel

## Overview

With `channels=["shared_memory"]`, every member of a swarm gets a `shared_memory` tool with the commands and parameters of inspect_ai's `memory()` (view, create, str_replace, insert, delete, rename), and `append` and `changes` commands of its own, over one board of files that lives for the swarm run. Every write goes through the swarm's bus as a record stamped with the member that made it, so storm controls and evidence apply to it as they do to messages, and sentinel's tool stages see each call. Reading a file shows its content inside a fence that names its last writer and version. Every result ends with a status line naming the files other agents changed since the calling loop last viewed them, by swarm-assigned ids such as `f-3`, never by path, and the `changes` command returns that line alone (with the messages channel, followed in the member's own loop by its unread count). The swarm adds nothing to a member's conversation (decision: Ransom, 2026-10-27; [The status line](#the-status-line)). A member that needs a peer's work waits with the bus's `swarm_wait` tool, which comes with this channel and which a write to the file or directory it watches ends ([swarm-wait.md](swarm-wait.md)).

A member's subagents (deepagent's `general()` children, background ones included) use the board as the member, as Epoch's children use their shared `memory()` today; each read and write also records which of the member's loops made it. Writes that would replace or move content a loop has not seen in its current version are refused, so a stale writer gets an error telling it to look again instead of silently overwriting a peer. The board is bounded in file count, file size and total size, and members' write rates are limited. A view longer than the tool output limit is truncated by Inspect, as any tool's result is. This is the channel M2 builds on the bus, and the evidence it writes is what the later dependency-linked critical path needs.

## Background

This is D-1 of [swarm-implementation-plan.md](swarm-implementation-plan.md#designs): the first channel with records, implementing the interface of [swarm-communication.md How channels plug into the bus](swarm-communication.md#how-channels-plug-into-the-bus), for Epoch's LeanOpenProblems port ([swarm-lean-open-problems.md Recommendation 7](swarm-lean-open-problems.md#7-m2-a-shared-memory-channel-through-the-bus)). M2-7 (member binding) and M2-8 (this channel) are built from it. It keeps every decision of the other designs, and settles whether a member's descendants reach the board, as Ransom decided this design should ([swarm-implementation-plan.md Decisions](swarm-implementation-plan.md#decisions), item 7).

Code references are to inspect_ai `main` at `a11afc943`. Paths are relative to inspect_ai's root unless they name this repository. Claims marked *(spike)* were checked by running code against that commit on both anyio backends where concurrency matters; the spikes are described where they are cited.

## Why

Epoch's swarm talks only through a shared `memory()` board ([Lean, Their swarm](swarm-lean-open-problems.md#their-swarm)), and under inspect_swarm's tool-state scope such a board needs an explicit instance, `memory(instance="board")`, which M1 supports as an observed channel. An observed board has none of what the bus gives messages: no sender, no fence, no evidence of who wrote or read what, no interception before a write, no bound on volume, and last writer wins. The Lean analysis names a bus-routed board as what the port gains (Recommendation 7), M2's "Done means" asks for one, and the dependency-linked critical path, deferred from M1, needs attributed writes and reads that an observed board cannot give ([swarm-implementation-plan.md M1-11](swarm-implementation-plan.md#inspect_swarm)).

The bus design leaves a channel's semantics to the channel: what a write record holds, how a file's fence names its writer, what the status line says about files whose paths are model-chosen, whether `create` over a file overwrites it, who may delete a file, what compare-and-swap means for these commands, and whether the many loops inside one member (Epoch runs up to 64 background children per member) may use the board at all, which the bus's default binding rule forbids. An implementer needs one answer to each.

## Goals and non-goals

Goals:

- A `@swarm_channel` factory with memory's command set over per-run channel state, routed through the bus, with plain-value configuration that logs faithfully.
- The write record, fencing of reads, the status line, and the semantics of `create`, `delete`, `rename`, `str_replace` and concurrent writes, each with its reason.
- A decision on descendant access, with its binding rule, attribution to member and loop, and the meaning of `read` evidence with several readers per member.
- The evidence the dependency-linked critical path needs, so it can be built later without changing the bus.
- Storm controls.
- How it relates to `memory(instance=...)` and how a task migrates.
- Security for model-written paths and contents, and a test plan.

Non-goals:

- The `messages` channel, notes, task lists or boards with posts; push delivery (reminders, injection, urgent messages). They stay as [swarm-communication.md](swarm-communication.md) describes them.
- Changing inspect_ai's `memory()`. Its private-memory framing and its own quirks are listed under [Not this design](#not-this-design).
- The dependency-linked critical path metric itself (future work in the plan); only the evidence it needs.
- Seeding the board, read-only members, or exposing the final board to scorers ([Not this design](#not-this-design)).

## Current behaviour

### inspect_ai's `memory()`

All in `src/inspect_ai/tool/_tools/_memory.py`.

- **State.** Files live in the sample store as `MemoryStore` (`files: dict[str, str]`, an explicit `dirs: list[str]`, a seeding flag), namespaced only by `instance` (`:15-18`, `:113`).
- **Tool.** `@tool(parallel=True)` with no `max_output` (`:21`). One tool, `command: Literal["view", "create", "str_replace", "insert", "delete", "rename"]` with `path`, `file_text`, `old_str`, `new_str`, `insert_line`, `insert_text`, `view_range`, `old_path` and `new_path` (`:61-72`). Its description frames it as the agent's own memory: "View your memory directory at the start of your work to recover any earlier progress" (`:73-82`). `readonly=True` exposes only `view` (`:56-59`, `:136-166`); `initial_data` seeds files once (`:49-54`).
- **Paths.** Must start with `/memories`, may not contain a null byte, and are `posixpath.normpath`-ed and kept under the root (`:169-185`); backslashes become slashes (`:176`). No other character or length rule: *(spike)* a path containing a newline and `<x>` was created and listed verbatim.
- **view.** A directory lists files and directories up to two levels deep, under a header that says "excluding hidden items" though none are excluded (`:231-252`, `:273-279`; *(spike)* `/memories/.hidden` was listed). A file is shown as `cat -n` output, each line prefixed by its number in six columns and a tab (`:255-259`), optionally restricted by `view_range` (`:285-311`).
- **create** overwrites an existing file ("Unlike text_editor, memory tool allows overwriting", `:324`) and creates parent directories (`:202-228`). Line endings are normalised to `\n` (`:204`). *(spike)* A file can be created at a directory's path and at `/memories` itself; `view` then shows the directory and never the file.
- **str_replace** fails unless `old_str` occurs exactly once (`:354-367`), so it is a weak compare-and-swap: it fails when the text it targets has changed. It applies `expandtabs()` to the whole file before writing (`:350-352`), so *(spike)* an edit anywhere rewrites every tab in the file as spaces.
- **insert** inserts after line `insert_line`, `0` to the line count (`:410-435`), against whatever the file holds now.
- **delete** of a directory removes everything under it (`:457-470`); *(spike)* `delete /memories` empties the board. **rename** onto an existing file overwrites it silently (`:521`; *(spike)* confirmed).
- **No limits of its own.** Nothing bounds file count, file size or total size. The only bound is Inspect's tool-output truncation: with no `max_output`, a result over the generate config's `max_tool_output`, else 16 KiB, is cut and wrapped in a "too long to be displayed" notice (`src/inspect_ai/model/_call_tools.py:1561-1572`), so a large file is shown truncated. `max_output=0` turns truncation off for a tool (`src/inspect_ai/tool/_tool_def.py:66-70`, `src/inspect_ai/_util/text.py:71-73`).
- **No awaits.** Each call runs to completion without yielding, so calls are atomic with respect to each other (deepagent relies on this, `src/inspect_ai/agent/_deepagent/agent_tool.py:992-994`).

### The name `memory` is special in inspect_ai

- **Anthropic's native memory tool.** For Claude 4+ models, a tool named `memory` whose parameters are exactly memory()'s is sent as Anthropic's built-in `memory_20250818` type with no description of ours (`src/inspect_ai/model/_providers/anthropic.py:2559-2587`), and the request gains a beta header (`:864-867`). The model then sees Anthropic's own definition of the tool.
- **Compaction.** Inspect's compaction memory integration treats calls to a function named `memory` as saved notes: it replaces their `file_text`, `insert_text` and `new_str` arguments with "(content saved to memory)" after compaction, and its warning tells the model to "Use memory() to save concise notes" (`src/inspect_ai/model/_compaction/memory.py:11-14`, `:17-52`, `:64-74`).
- **deepagent adds its own `memory()`.** With `memory=True` (the default), deepagent appends `memory_tool()` to the top-level tools unless one is already present (`src/inspect_ai/agent/_deepagent/deepagent.py:191-193`). The check finds a registry tool or `ToolDef` named `memory` (`agent_tool.py:894-909`); a tool behind a `ToolSource` is not seen.

### Who uses a shared board today

- **Epoch's LeanOpenProblems swarm** is the one user found: 32 members, each a `deepagent` with `background=64` and `subagents=[general()]`, with a default-instance `memory()` in its tools as "the only channel between you" ([Lean, Their swarm](swarm-lean-open-problems.md#their-swarm)).
- **Nothing else.** In inspect_ai, inspect_evals, inspect_swe, inspect_flow, inspect_scout and inspect_sentinel, the only non-test `memory(instance=...)` is inspect_ai's documentation of two private instances (`docs/tools-standard.qmd:818-819`). The only shapes this design serves are therefore the ones Epoch's board uses: whole-file notes written with `create`, edited with `str_replace` and `insert`, read with `view`, by native `react()` and `deepagent()` members and their `general()` children.

### How descendants reach a member's tools

- **Tools flow to `general()`.** deepagent's `tools` become `general()`'s tools when its `tools` is left at `"default"` (`deepagent.py:160-166`, `:330-337`). deepagent's own memory tool does not: `general(memory=False)` is the default (`src/inspect_ai/agent/_deepagent/general.py:38`, `:57-59`), and a subagent gets a fresh `memory()` only when it asks for one (`agent_tool.py:942-949`). So a board passed in `tools`, as Epoch's is, reaches every `general()` child, and so does a swarm tool source.
- **Synchronous children** run under `run()` in their own agent span (`agent_tool.py:612-630`). **Background children** run in a deepagent registry's task group or, when the sample's group is live, through `background()`, which starts them in the sample's task group (`agent_tool.py:633-688`, `src/inspect_ai/util/_background.py:81`), each in an agent span of its own (`agent_tool.py:747`). D-2 puts them in an owner per member that the swarm sets as `background()`'s target ([swarm-background-members.md](swarm-background-members.md)).
- **What a child's tool sees** *(spike: a `deepagent(tools=[source], subagents=[general()], background=True)` run under `run(..., name="worker-1")` after setting a ContextVar, on mockllm, asyncio and trio)*: the tool source was resolved in the top-level loop, the synchronous child and the background child; in all three the tool read the ContextVar's value, `current_agent_span_id()` returned that loop's own agent span (`src/inspect_ai/util/_span.py:88-90`, `:140-141`), and `current_agent_channel()` returned a distinct agent channel per loop. Both children's agent spans were children of the parent's `agent` tool span inside the member's agent span, so the member's span subtree holds every loop.

### The bus

[swarm-communication.md](swarm-communication.md) designs, and M2-6 and M2-7 build:

- `Record` with `channel`, `kind`, `sender`, `to`, `recipients`, `payload`, `op`, `sender_span_id` and `tool_span_id` ([Records and the bus](swarm-communication.md#records-and-the-bus)); `Bus.deliver()` with step 0 (bind, resolve addresses, `validate()`), step 1 (the bus hook, which is later work, not M2 ([swarm-communication.md Monitoring](swarm-communication.md#monitoring-sentinel-first-the-bus-hook-for-the-rest))), step 2 (liveness and storm checks), step 3 (`sent` evidence) and step 4 (`apply()`, `delivered`). In M2 `deliver()` has no `await`.
- `Channel.name`, `prefix`, `check(roster)` and `open(run)`, and a per-run `ChannelState` with `tools()`, `validate()`, `apply()` and `quiescent()` ([How channels plug into the bus](swarm-communication.md#how-channels-plug-into-the-bus)).
- The binding rule: `swarm_tools()` binds the member to the first agent channel it is resolved in, returns no tools in any other agent channel; this design decides how the shared memory changes it ([Descendants](#descendants); [Members and identity](swarm-communication.md#members-and-identity)).
- The shared fence, a label and not a boundary, status lines with fixed templates and swarm-assigned ids, and `read` evidence ([Fencing](swarm-communication.md#fencing), [How members learn of changes](swarm-communication.md#how-members-learn-of-changes), [Evidence and provenance](swarm-communication.md#evidence-and-provenance)). The bus writes no post-hoc `exposed` evidence ([swarm-communication.md Alternatives considered](swarm-communication.md#alternatives-considered)).

The bus needs inspect_ai's swarm registry types ([AI-1](swarm-implementation-plan.md#inspect_ai); `src/inspect_ai/_util/registry.py:62-63`). Under the tool-state scope ([AI-2](swarm-implementation-plan.md#inspect_ai)), which M1-4 uses, a member `w-1`'s default `memory()` resolves to the instance `"@w-1"` (`"@outer/w-1"` when the swarm itself runs inside a scope `outer`) ([swarm.md Members](swarm.md#members)).

## Design

### At a glance

```
 member worker-1 (deepagent)                           member worker-2
 ┌──────────────────────────────────────┐              ┌────────────────────────┐
 │ top loop      general() child  bg child│            │ top loop               │
 │   │ shared_memory(...)  │          │   │            │   ▲ status: f-3 changed │
 └───┼──────────────────────┼──────────┼───┘            └───┼────────────────────┘
     │ write: sender=worker-1, loop=<agent span>             │ view f-3 → <peer_file ... last_writer="worker-1">
     ▼                                                       │
 ┌──────────── Bus.deliver(record) ──────────────────────────┴──────────┐
 │ 0 bind member, compute op against the board   1 bus hook (later)     │
 │ 2 sender live, rate, admit(): state unchanged, size limits           │
 │ 3 sent evidence                    4 apply: new version, wake waits  │
 └──────────────────────────────────────────────────────────────────────┘
        per-run board state: files {f-3: path, content, version, writer, record}
```

### Configuration

```python
# src/inspect_swarm/_channel/shared_memory.py
@swarm_channel
def shared_memory(
    max_files: int = 10_000,                      # files on the board
    max_file_bytes: int = 1_000_000,              # UTF-8 bytes of one file's content
    max_file_lines: int = 100_000,                # lines in one file
    max_board_bytes: int = 100_000_000,           # UTF-8 bytes of all files together
    rate: tuple[int, float] | None = (60, 60.0),  # writes per member per sliding window (s); None disables
    max_wait: int = 600,                          # seconds; the longest swarm_wait (swarm-wait.md)
) -> Channel: ...
```

- **Names.** Registered as `inspect_swarm/shared_memory`, so `channels=["shared_memory"]` and `-T channels=shared_memory` resolve it with its defaults ([swarm-api.md Resolving names](swarm-api.md#resolving-names)). The channel's `name` is `"shared_memory"` (records' `channel`) and its `prefix` is `"w"` (record ids `w-14`). Its tool is `shared_memory`, and the board's root is `/shared_memory`.
- **Logging.** Every parameter is a plain value, so the plan step logs `{"type": "swarm_channel", "name": "inspect_swarm/shared_memory", "params": {...}}` and replay rebuilds it; `rate` also accepts its list form, which is how a tuple comes back from a log ([swarm-communication.md Configuration](swarm-communication.md#configuration)). Two arms that differ in any parameter, or in whether the channel is listed, get different eval-set identifiers.
- **Validation** when `shared_memory()` is called raises `ValueError` below: `max_files`, `max_file_bytes`, `max_file_lines` and `max_wait` 1; `max_board_bytes` `max_file_bytes`; `rate` a positive count and a positive window. No bound has a maximum.
- **`check(roster)`** at `swarm()` construction raises `ValueError` for a member name outside `^[a-z][a-z0-9_-]{0,47}$`, the grammar of [swarm-communication.md Addressing](swarm-communication.md#addressing), because writer names appear in fence attributes and status lines. A name defaulted from a factory is reported with the fix, `member(..., name=...)`.
- **`instructions(member)`** is a fixed template: the board is shared by every member of the swarm and their subagents, it is reached with the `shared_memory` tool under `/shared_memory`, files are shown between `<peer_file>` tags whose `last_writer` attribute names the agent that last wrote them, the status line and the `changes` command name changed files by ids such as `f-3`, which `view` takes as its `file_id`, `changes` checks what other agents changed without viewing anything, a file must be viewed in its current version before it is overwritten, edited by line, renamed or deleted, and a member waiting for another member's work calls `swarm_wait` rather than polling. It names no member other than the reader and nothing a member wrote ([swarm-api.md Security](swarm-api.md#security)).
- **Bridged members** get the tool from `swarm_bridged_tools(["shared_memory"])`, and their CLI is one loop ([Bridged members](#bridged-members)).

**Why the tool is not called `memory`.** It keeps memory()'s commands and parameter names, which models know, but a tool named `memory` with exactly those parameters is sent to Claude 4+ models as Anthropic's native memory tool, so our description, which says the board is shared and fenced, would never reach the model; compaction's memory integration would treat board writes as the member's private notes; and a deepagent member would also get its own private `memory()` under the same name, since deepagent cannot see a tool behind a tool source ([Current behaviour](#the-name-memory-is-special-in-inspect_ai)). A distinct name and root keep the private memory and the board apart, which also lets a member keep private notes in deepagent's `memory()`.

### The board's state

`open(run)` creates one `SharedMemoryState` per swarm run, kept on the run's bus; nothing is stored on the `Channel`, the `swarm()` object or at module level ([swarm-api.md Channels](swarm-api.md#channels)).

```python
@dataclass
class BoardFile:
    id: str                 # "f-3": swarm-assigned at create, kept across renames, never reused
    path: str               # current path, grammar-checked; for a tombstone, the path it had
    content: str | None     # line endings normalised; None once deleted
    version: int            # 1 at create; +1 for every write, a rename and the delete included
    deleted: bool           # True from the delete on: the entry is a tombstone
    writer: str             # member that wrote the current version (for a tombstone, that deleted it)
    record: str             # record id of that write ("w-17")
    loop: str               # agent span id of the loop that wrote it
    peer_version: int       # the latest version written by another loop than `loop` (0 if none)
    peer_writer: str | None # the member that wrote `peer_version`

class SharedMemoryState:                   # implements ChannelState
    files: dict[str, BoardFile]            # by id, tombstones included; live paths indexed separately
    seen: dict[str, dict[str, int]]        # loop agent span id -> file id -> version that loop has seen (0: knows the file only from its own blind append)
    commits: int                           # the last commit sequence number given out
```

- **Deletion is a version.** `delete` gives each file it removes one more version, with `deleted=True`, `content=None` and the deleting member, loop and record, and frees its path. A tombstone holds no content and does not count against `max_files` or `max_board_bytes`, and its id is never reused. So every status and wait rule below compares integer versions for live and deleted files alike, and the deleting loop is known for deletions as for any write.
- **Directories are implicit.** A directory exists while a file is under it; `/shared_memory` always exists. There is no empty directory, and a file and a directory never share a path.
- **Paths** must match `/shared_memory(/C){1,8}`, where each component `C` matches `[A-Za-z0-9._-]{1,64}` and is not `.` or `..`, with at most 160 bytes in all. Anything else is refused with a `ToolError` that states the rule; nothing is normalised. The rule keeps paths safe as fence attributes with no escaping, keeps them out of every harness-written line, and refuses rather than silently rewrites what a model typed ([Security](#security)). memory()'s own paths are wider ([Current behaviour](#inspect_ais-memory)), and Epoch's board needs nothing outside this grammar.
- **A loop** is the agent span a call runs in, `current_agent_span_id()` at call time: the member's top-level loop or one of its descendants ([How descendants reach a member's tools](#how-descendants-reach-a-members-tools)). `seen` is per loop because what a loop has seen is what is in its own context.
- **`seen` is also what `swarm_wait` reads**: a wait returns while a file under its filter has a version by another loop above what the loop has seen (the current version, or, when the loop's own blind append wrote the current one, the peer version before it), and sets no mark of its own here ([swarm-wait.md What wakes a wait](swarm-wait.md#what-wakes-a-wait)).

### The tool

`SharedMemoryState.tools()` returns one tool, built per run with `parallel=True` and no `max_output`, with memory()'s signature and parameter descriptions adapted to the root and the rules below, and two parameters of its own after memory()'s, so positional arguments keep their places: `append_text` for `append`, and `file_id`, which `view` takes in place of `path`. Every command first reads the member from the swarm's ContextVar and refuses ("`worker-1` has ended") unless the member is `running`, so no loop of a member that has ended can read or write. No background child outlives its member: the member's owner ends it, and its cleanup ends, before the member ends ([swarm-background-members.md Statuses, ended, and the record](swarm-background-members.md#statuses-ended-and-the-record)). Results end with the status line ([The status line](#the-status-line)).

| Command | Semantics (differences from memory() in bold) |
|---|---|
| `view` | A directory: **every file under it, at any depth** (memory() lists two levels of files and directories), one line each with id, version, last writer and path, as a fenced listing; the listing is bounded by `max_files`, so the root listing always shows the whole board. A file, by `path` or by a file id such as `f-3` given as `file_id`: its content, fenced, with memory()'s `cat -n` numbering and `view_range` rules. **`path` and `file_id` together are refused, and one of them is required.** **A tombstone's id answers that the file was deleted, by which member, in a fixed sentence.** Marks the version shown (a tombstone's included) seen by this loop. A listing marks nothing seen. Not a record. |
| `create` | Writes a new file. **Over an existing file it overwrites only if this loop has seen the file's current version; otherwise it is refused** ("f-3 exists at version 4, last written by worker-2; view it before replacing it"). Refused at a directory's path, or under a path that is a file. |
| `str_replace` | As memory(): `old_str` must occur exactly once in the file's current content, `new_str` defaults to empty. This is the compare-and-swap: the check runs again against the board as it is when the write is committed ([Concurrency](#concurrency-and-compare-and-swap)). Needs no prior view. **No tab expansion.** |
| `insert` | As memory(), after line `insert_line`. **Refused unless this loop has seen the file's current version**, because a line number from an older version may point anywhere now. **No tab expansion.** |
| `append` | **Not in memory().** Adds `append_text` at the end of the file as it is when the write commits, on a new line unless the file is empty or already ends with a newline, and creates the file when the path has none, under the same namespace rules as `create`. `append_text` must not be empty. **Needs no prior view** ([The seen rule](#the-tool)). |
| `delete` | A file, or a directory and every file under it. **Refused unless this loop has seen the current version of every file it removes. `/shared_memory` itself cannot be deleted.** |
| `rename` | A file or a directory, keeping each file's id. **Refused onto an existing path** (delete it first), **into its own subtree, when a derived path would break the path grammar (depth or length), and unless this loop has seen the current version of every file it moves. The root cannot be renamed.** |

Every write gives each file it touches a new version and makes the writing loop's `seen` that version, except a blind append: an append does so only when the loop had seen the version it extended, or created the file. Line endings are normalised as memory() does.

**Write results carry no content.** memory()'s `str_replace` and `insert` return lines around the edit (`_memory.py:373-381`, `:426-443`), which would show a writer peers' text, unfenced and with no `read` evidence, without a view: a member could replace a known status marker and receive another member's surrounding instructions. Every write here returns a fixed acknowledgment instead, naming only the caller's own paths, file ids and versions: `Edited /shared_memory/notes/lemma.md (f-3, now version 5).`, `Created ... (f-3, version 1).`, `Inserted text after line 12 of ... (f-3, now version 6).`, `Appended to ... (f-3, now version 7).` (an append that creates its file is acknowledged as a create), `Deleted 2 files under ... (f-3, f-4).`, `Renamed ... to ... (2 files).` A model that wants to check its edit views the file, which is fenced and evidenced like any read.

**The seen rule, and why.** create-over-existing, insert, delete and rename act on content or positions the writer may never have seen; with 32 members and their children writing, memory()'s last-writer-wins loses peers' work silently, and a whole-board `delete` is one call. Requiring the loop to have seen the current version turns each of those into an informed action, refused with an error that says what changed and by whom, and costs a model one `view`. It leaves the common patterns untouched: a member rewriting its own status file with `create` has seen it (its own write counts), and `str_replace` carries its own check. `append` needs no view either: it computes nothing from the file's content or positions, so it is not a compare-and-swap, and there is nothing a stale view could get wrong. But a blind append does not acknowledge what it did not see (decision: Ransom, 2026-10-22): unless the loop had seen the version it extended, its `seen` stays where it was, so create-over-existing, insert, delete and rename on that file still need a view, and the peer content before the append stays news to the loop (in its status line and its waits) until it views the file. A loop that had never seen the file gets `seen` 0 for it: it knows the file without having seen any version, so a peer's later deletion of the file is news to it, as for a file it viewed. Every other own write still counts as seen. Without it, adding a one-line entry to a log that many members write to needs either a current view, which goes stale before the write lands, or a `str_replace` anchor that peers keep moving; in one experiment run 20 such posts were refused and two members never got one through. It is a guard against stale writers, not against hostile ones: a member can view a file and then delete it ([Security](#security)).

**Who may delete or rename another member's file.** Any member, under the seen rule. Files belong to the board, not their author: Epoch's members clean up and reorganise shared notes, a file's last writer is often not its author, and a member that ended leaves files nobody else could ever remove under an owner rule. Nothing is lost to analysis, because every write is in the evidence and the board's history can be replayed ([Evidence](#evidence)).

### The write record

Each write is one `Record` ([swarm-communication.md Records and the bus](swarm-communication.md#records-and-the-bus)):

- `channel="shared_memory"`, `kind` the command (`"create"`, `"str_replace"`, `"insert"`, `"append"`, `"delete"`, `"rename"`), `sender` the member from the ContextVar, `wake=True`, `reply_to=None`. `wake=True` means that the write may end members' waits whose filter it matches ([swarm-wait.md Channels that wake waits](swarm-wait.md#channels-that-wake-waits)); every write sets it, and the tool has no parameter for it. M2's `Record` has no `origin` or `via`; they come back with internal records and bridged bus tools ([Records and the bus](swarm-communication.md#records-and-the-bus)).
- `to=()` and `recipients=()`: a board write is a change to shared state, not a delivery, so it has no addresses ([Changes to the bus](#changes-to-the-bus)).
- `sender_span_id` is the writing loop's agent span and `tool_span_id` the tool span the write ran in; together they attribute the write to the member and to the loop that made it.
- `payload` is the text the model wrote that enters the board: `file_text` for create, `new_str` for str_replace, `insert_text` for insert, `append_text` for append, empty for delete and rename. It is what a later bus hook's `modify` would replace, and it is stored and recorded as typed.
- `op` is the operation, computed by the tool against the board when it is called:

```json
{"command": "str_replace", "path": "/shared_memory/notes/lemma.md",
 "old_str": "status: open",
 "files": [{"file": "f-3", "path": "/shared_memory/notes/lemma.md", "base": 4, "version": 5}]}
```

  `files` lists every file the write changes, with the version it was computed against (`base`, `null` for a new file) and the version it produces (`version`; a delete's entries also carry `"deleted": true`); a rename's entries carry `old_path` and `new_path`. `insert` adds `insert_line`. An append's op is `{"command": "append", "path": ..., "files": [{"file", "path", "base", "version"}]}`, one entry, with `base: null` and `version: 1` when the append created the file. A new file's id is allocated when the tool computes the op, from a per-run counter, so ids are deterministic for a run and may skip numbers when writes are refused. The op in `sent` is what the tool computed when it was called; what was applied, which can differ for a str_replace that commits after the bus hook's `await` (later work) ([Concurrency](#concurrency-and-compare-and-swap)), is recorded in `delivered` with the commit sequence number.

Why a delta payload and not the whole resulting file: the evidence stays proportional to what each member wrote rather than to file size times edits (a 16 KB file edited a hundred times would otherwise log 1.6 MB), and a monitor sees exactly the new text the writer is adding. A monitor that wants the resulting file can ask the channel; analysis gets every version by replaying the applied writes in commit order (the `delivered` event's `delivery.seq`), since every step (the edit, then line-ending normalisation) is deterministic.

### Through the bus

1. **The tool** checks the member is running, validates the command and path, computes the op against the board and the loop's `seen` (every refusal in the table above is raised here, as a `ToolError` before a record exists, which the `ToolEvent` already records), builds the draft and calls `Bus.deliver()`. There is no `await` between computing the op and step 0.
2. **Step 0.** The bus binds the sender; with `to=()` it resolves no addresses. `validate()` checks the op's shape.
3. **Step 1.** Not in M2: the bus hook is later work ([swarm-communication.md Monitoring](swarm-communication.md#monitoring-sentinel-first-the-bus-hook-for-the-rest)). When it comes, it sees the record; its `modify` replaces the payload, and on a delete or rename, which have none, has no effect and is recorded.
4. **Step 2**, synchronous: the swarm is not stopping and the sender is still `running`; the bus's rate control; then the channel's `admit(record)`. **Admission recomputes the whole operation** from the record's command, arguments and payload (later, possibly modified by the bus hook) against the board as it is now, running every check the tool ran, with the same code, and the limits:
   - the namespace: a new path is free and is not a directory (no live file under it), and no ancestor of it is a file; a rename's every derived path is free, has no file as an ancestor, is outside the source's subtree, and fits the path grammar's depth and length;
   - the source set: the files a directory delete or rename covers now must be exactly the files in `op.files`, so a file created under the source while the bus hook ran (later) refuses the write rather than being deleted or moved unseen;
   - new files: an entry with `base: null` (a create of a new path) is not live yet, so it needs only that its allocated id is still unused and that its path passes the namespace checks above;
   - identity: every file in `op.files` with a non-null `base` is still live, under the same id, at the path recorded for it, so a write never lands on a different file than the one it was computed against (a file deleted and another created at its path, or moved away and replaced, refuses the write);
   - versions: every such existing file still has its `base` version (a str_replace or an append may instead apply to a newer version of the same file, below), and the seen rule still holds for the writing loop;
   - the result: `max_file_bytes`, `max_file_lines`, `max_files` and `max_board_bytes`.

   In M2 there is no bus hook, so nothing can have changed since the tool ran and admission repeats the tool's checks; once the hook's `await` exists, admission catches every write that landed during it. A refusal rejects the write with a `ToolError` naming the check, and step 3's `sent` event records it.
5. **Step 3.** `sent` evidence with the record.
6. **Step 4.** `apply()` installs the result admission computed (it cannot fail), gives the write the run's next commit sequence number, updates `seen` for the writing loop, writes `delivered` with that number and the applied `files`, and returns, as `delivered.notify`, every running or idle member to whose bound top loop the new version is news ([The status line](#the-status-line)). The test is the writing loop, not the writing member: a member's own top-loop writes are never news to it, but a write by one of its children is, so the parent is listed for its child's writes and deletions as for peers'.

The tool then returns its content-free acknowledgment ([The tool](#the-tool)) and the status line.

### Concurrency and compare-and-swap

- **One order, the commit order.** Every write's admission and application run in steps 2 to 4 with no `await` between them, so writes are totally ordered by the commit sequence number `apply()` gives them, and each sees the board exactly as the previous one left it. Record ids are not that order: an id is given when the draft becomes a record, before the commit checks, so a refused write keeps its id, and once the bus hook's `await` exists `w-1` can still be waiting on the hook while `w-2`, and a later edit built on `w-2`, commit. Record ids stay as attempt ids, which correlate a write's `sent` and `delivered` (and later the hook's decision); replay and the dependency graph order writes by the `delivered` event's `delivery.seq`.
- **str_replace is the compare-and-swap.** Its `old_str` check runs when the tool computes the op, against the current content; in M2 there is no `await` before step 4, so check and write are atomic. Once the bus hook's `await` exists, admission runs the check again on the content as it is at commit: if the target is still the same live file (the same id at the same path, per admission's identity check) and `old_str` still occurs exactly once in its current content, the edit applies to that current version, whatever else changed in the file meanwhile, and `delivered` records the base it was actually applied to; otherwise it is refused ("f-3 changed to version 6 while your edit was pending and `old_str` no longer occurs exactly once; view it and retry"). A file that was deleted, renamed, or replaced by a new file at the same path is refused even when the new content holds the same `old_str` ("f-3 was deleted while your edit was pending; view /shared_memory and retry"), because the edit was computed (and, with the bus hook, approved) against `f-3`. So a str_replace succeeds exactly when its file is unchanged in identity and its target text is unchanged and unique at the moment it commits, with or without the bus hook; that is what models expect from the command, and it needs no version argument in the schema.
- **append is not a compare-and-swap.** It adds its text at the end of the file as it is at commit. In M2 that is the version the tool saw; once the bus hook's `await` exists, admission applies it to the current version of the same live file whatever else changed meanwhile, as for a str_replace, and `delivered` records the base it was applied to. The identity check still holds: an append to a file that was deleted, renamed, or replaced at its path while it was pending is refused, and an append that would create its file is refused, like a racing create, if another write created that path first. Concurrent appends to one file all land, in commit order.
- **Position and replacement writes** (insert, create over an existing file, delete, rename) are version compare-and-swaps through the seen rule: the version the loop saw must be the current one when the tool runs, and still current at admit.
- **Reads are not records.** `view` reads the board synchronously and marks what it showed seen; a view is never torn by a concurrent write.
- **Parallel calls from one loop** (`parallel=True`, as memory() is) are ordered the same way; a second call in one turn sees the first one's result.

### Fencing

A file view:

```
<peer_file id="f-3" path="/shared_memory/notes/lemma.md" version="5" last_writer="worker-2">
     1	...
</peer_file>
Shared memory: 2 files changed since you last viewed them (f-2, f-9).
```

A directory view lists, inside `<peer_listing>`, one line per live file under the directory at any depth, sorted by path: its id, version, last writer and path. Directories need no entries of their own, since every file's full path is shown and the board holds at most `max_files` files; so a file at any depth, and every file a status line's "and N more" left out, is found from one listing of the root. Paths are peer-chosen text, so the listing is fenced too.

- **Attributes.** A file's fence has `id`, `path`, `version` and `writer`. `id` and `version` are swarm-generated, `writer` is roster-validated, and `path` matches the path grammar, which has no quote, angle bracket or space; none needs escaping. The listing's fence has none: its `path` would always be the call's. The fence carries no record id, since no command takes one and the id and version already identify the write, and no line range, which repeats the call's `view_range` while the body is already line-numbered; the `read` evidence keeps both ([Evidence](#evidence)). The version stays because write acknowledgments, refusals and listings all speak in versions (decision: Ransom, 2026-10-23).
- **No header.** A view or listing is the fence alone. The fence and its `writer` attribute show where the content came from, and the instructions and tool description say so once each, with no stance on how to treat it: the board is where members coordinate and divide work, so telling them on every read to treat peers' files as non-instructions would push the behaviour being measured. An eval author who wants that stance puts it in the member's prompt (decision: Ransom, 2026-10-23).
- **The last writer.** The fence names the member whose write produced the shown version. A file several members edited holds their text together; the fence does not attribute lines, and the evidence does ([Evidence](#evidence)).
- **A label, not a boundary.** The fence tells the reader where the content came from; it does not protect anything. A file holds what its writers wrote, and nothing in it is refused or removed, so a member can write text that looks like a fence, another member's file, or text the swarm writes, such as a status line (decision: Ransom, 2026-10-27). A write-time check could not prevent this: Inspect cuts a long view in the middle and joins the halves, so a member can split a tag across the cut, and the joined result shows a fence that no check of the file saw. What holds is that file contents reach members only as tool output, and that evidence comes from bus events and ids, never from result text ([Evidence](#evidence)). A channel that needs stronger guarantees, for example for multi-agent security experiments, must provide them itself ([swarm-communication.md Fencing](swarm-communication.md#fencing)).

### The status line

The swarm adds no message to a member's conversation; a loop learns of changes from the status line, the `changes` command and `swarm_wait` ([swarm-communication.md How members learn of changes](swarm-communication.md#how-members-learn-of-changes)). Notices at the turn boundary were rejected: in a large swarm someone has almost always written something during any turn, so a member would get one every turn, and an automatic message needs thresholds that are hard to pick; a tool lets the member ask when it cares (decision: Ransom, 2026-10-27).

- **News.** A file is **news** to a loop when the latest version of it written by a different loop (a tombstone's included) is above the version the loop has seen: its current version, or, when the current version is the loop's own blind append, the `peer_version` before it, named by its writer; and, for a tombstone, the loop has seen or written (a blind append's `seen` 0 included) some earlier version of it (a file created and deleted by peers before this loop ever heard of it is not news). News depends only on what the loop has viewed, so a file stays news across turns until the loop views it. A loop's own writes are never news to it, nor do they hide the peer content a blind append followed; its children's writes are, deletions included, since they are not in its context until the child reports: a child that deletes the board's last file makes that tombstone news to its parent, attributed to the child's loop.
- **The status line** ends every `shared_memory` result, in every loop: `Shared memory: N files changed since you last viewed them (f-2, f-5 new, f-9 deleted).` when N > 0, listing the files that are news to that loop. Its only variables are counts, file ids with the fixed markers `new` and `deleted`, and roster names; at most ten ids are listed, then "and N more", and the root listing shows every live file. It never contains a path, a file's content, or anything a member chose. It reports and marks nothing: a file stays in it until the loop views that file or id.
- **`changes`** returns the status line alone, or `Shared memory: no files changed since you last viewed them.` It marks nothing seen and writes no `read`, so a member can check what other agents changed without a listing that grows with the board.
- **Deletions are one-shot.** A tombstone's version is final, so once the loop views its id (which marks the tombstone seen), it is never news again.
- **File ids are how the status line refers to files** because paths are member-chosen ([swarm-communication.md How channels plug into the bus](swarm-communication.md#how-channels-plug-into-the-bus), "Names a member chooses ... are payload ... never in status lines"). That is why `view` takes an id, as `file_id`: a status line is actionable in one call without the harness repeating a path. The id has its own parameter, not `path`, so that a model is not told to pass an id where the tool says a path goes. The write commands take only paths: one given `file_id` is refused with a message that it takes the file's path, which a view shows. A file id given as any path argument (`path`, `old_path`, `new_path`, and `swarm_wait`'s `path`) is refused with a message that says it is a file id and names `file_id`, rather than the path grammar's error, which does not repeat what was typed; repeating an id is safe, since its grammar is fixed.

### Descendants

**Decision: a member's descendants read and write the board as the member.** deepagent's `general()` children, synchronous and background, and any nested loop given `swarm_tools()`, get the `shared_memory` tool, and their writes are records whose `sender` is the member.

- **Why.** Epoch's children read and write their board today, and both of their configs use background children ([Who uses a shared board today](#who-uses-a-shared-board-today)). A board restricted to the top loop would change the experiment: the children, which do most of the proving, would lose the board, the channel the swarm paragraph tells them is "the only channel between you", so the port's results would not be comparable to Epoch's. The reason the bus gives one reader per inbox, that a read marks messages read for the member ([Members and identity](swarm-communication.md#members-and-identity)), does not apply to a board: viewing a file consumes nothing, and each loop's `seen` is its own.
- **The binding rule for this channel.** `Channel` gains a class attribute `reach: ClassVar[Literal["loop", "member"]] = "loop"`, and this channel sets `"member"`. `swarm_tools()` still binds the member to the first agent channel it is resolved in during an activation, and that loop still alone gets every `"loop"` channel's tools. Resolved in any other agent channel of the member, it now returns the tools of the `"member"`-reach channels instead of none. Nothing else in [Members and identity](swarm-communication.md#members-and-identity) changes, and the later messages channel keeps `"loop"`.
- **Attribution.** The member is the record's `sender`, bound from the ContextVar the children inherit *(spike)*. The loop is the agent span the call runs in (`sender_span_id` on writes, `span_id` on reads), plus `nested: true` when it is not the bound loop. A descendant does not need to resolve the tool source itself for this, because attribution reads the span at call time.
- **Rate and limits are the member's.** A member's 64 children share its `rate`, so descendants cannot multiply one member's write volume.
- **Background children and the drain.** While its member drains it is still live; while it is also `running`, the views and writes of a background child finishing a tool call are accepted, as part of the work the drain lets complete, and once a swarm stop has begun, writes are refused as for every loop. A persistent member that drains in `ending` ([swarm-background-members.md Statuses, ended, and the record](swarm-background-members.md#statuses-ended-and-the-record)) is not running, so its children's commands are refused. None follows the member's end, because the member's owner has ended its children by then ([swarm-background-members.md The drain at member end](swarm-background-members.md#the-drain-at-member-end)).
- **Supported shapes.** Members whose top loop is `react()` or `deepagent()`, and their `general()` children (deepagent's only nested loops that inherit tools), are the shapes this is designed and tested for. A custom agent that runs nested work outside agent spans makes all its calls look like one loop; its writes are still attributed to the member, and the shared `seen` only makes the rule more permissive for it. A bridged member's CLI is one loop by design ([Bridged members](#bridged-members)).

**With several readers per member, `read` means:**

- `read`: a loop read a file version (or a listing). Each has its own event in that loop's tool span, with the loop's span, so the evidence says which loop was shown which version. The result message carries no swarm metadata in M2 ([swarm-communication.md Records and the bus](swarm-communication.md#records-and-the-bus), "Records in model input"). Joining a view to a particular generation's input goes through its tool call id within that loop, and tool call ids can repeat within one loop as well as across loops (Inspect keeps the provider's id, `src/inspect_ai/model/_call_tools.py:412-416`, and some providers fall back to positional ids such as `tool_call_0_1`, `src/inspect_ai/model/_providers/groq.py:696`, `azureai.py:741`). No M2 use needs that join: the critical-path edges and the metrics read the events. An exact join for ORBIT's exposure observer is part of the ORBIT port ([swarm-orbit.md P2](swarm-orbit.md#p2-bus-extensions)).
- **The member has read** a write when any of its loops has. A child's read does not put the content in its parent's context; it reaches the parent only through the child's result, which analysis follows through the child's span. The `nested` flag lets an analysis count top-loop reads alone where that is the question.

**Checked against the member contract and the tool-state scope.** The factory-form member design builds each member's agent from its factory in the member's task, once per member per sample ([swarm-api.md The member contract](swarm-api.md#the-member-contract)); `swarm_tools()` holds no state and its tools come from the run's `SharedMemoryState` at resolution, so a factory-built agent, a built agent shared by samples, and a `swarm_tools()` object passed in `args` all reach the right run and member. The board lives on the bus, not in the sample store, so the tool-state scope does not apply to it, and a member's `memory()` at the default instance stays private to it under the scope as decided ([swarm.md Members](swarm.md#members)); the scope, too, is a ContextVar entered in the member's task, which children inherit as the spike shows for the member's.

### Bridged members

A bridged member (Claude Code or Codex through inspect_swe) gets the `shared_memory` tool from `swarm_bridged_tools(["shared_memory"])` ([swarm-communication.md Bridged members](swarm-communication.md#bridged-members)). **Its CLI is one loop to the board, with one `seen` shared by all its conversations** (decision: Ransom, 2026-10-30). The bridge keeps the proposing call and its span, and places the host call's `ToolEvent` under that span. The swarm uses the service task's agent context instead, which every bridged call shares, and treats all conversations of a bridged member as one loop ([swarm-communication.md Bridged tools](swarm-communication.md#bridged-tools)). This is the board's form of the messages channel's shared inbox:

- A view by any conversation marks the version seen for the CLI, so it satisfies the seen rule for the others (create over an existing file, insert, delete, rename) and takes the file out of their status lines and waits.
- A write from any conversation is the member's, from that one loop, so it is never news to another conversation of the CLI.
- The seen rule therefore guards the member against stale writes, not each conversation: a CLI subagent's view lets its parent overwrite a file the parent never viewed.
- Its `swarm_wait` lasts at most the smaller of the bridged-member wait limit (`swarm_bridged_tools(..., max_wait=280)`) and the bus's effective maximum, the largest `max_wait` of its open waiting channels ([swarm-wait.md Bridged members](swarm-wait.md#bridged-members)).
- A bridge given only `["shared_memory"]` in a swarm that also has the messages channel is refused on use, since the member could never read the messages peers send it ([swarm-communication.md Bridged members](swarm-communication.md#bridged-members)).
- Evidence is as below, with `via: "bridge"` and `nested: false`; `loop` is that agent span, and the tool span is the one inspect_ai opens for the host call.

### Evidence

Evidence follows [swarm-communication.md Evidence and provenance](swarm-communication.md#evidence-and-provenance): one communication event per act below, each naming the member, the loop that acted and whether that loop is nested. [swarm-event-types.md](swarm-event-types.md#how-inspect_swarm-writes-them) defines the fields and versioning. What this channel writes:

| Kind | When | Where | What it records |
|---|---|---|---|
| `sent` | step 3, every write that reached the bus | writer's tool span | the full record (its kind, the operation and the files it names, the payload, the writing loop and tool span); for a refused write, the control and reason. Later, with the bus hook: the hook's decision, and the original payload when modified |
| `delivered` | step 4 | writer's tool span | the record, its commit sequence number, and each file it changed with the version it was applied to (its base), the version it produced, its path and whether it deleted the file; and the running members to whose top loop the write is news, the writing member included when a child of it wrote |
| `read` | a `view` returns | reader's tool span | the read id; each file read, with its version, the record of its last write at that version, the line range if any, and whether it was a tombstone; for a directory view, that it was a listing, with every listed file; the reader's tool span; the records the result concerns (`records`, each shown file's last write) and those it depends on (`depends_on`: every write in a live file's history, a tombstone's delete, none for a listing), each dependency written once per loop ([What a result depends on](#what-a-result-depends-on)) |

**What the dependency-linked critical path reads** ([swarm-critical-path.md](swarm-critical-path.md)): each `delivered` event's record id and sender, which place a write at the sender's step, and each `read` and `waited` event's `depends_on`, which the board fills by its rule ([What a result depends on](#what-a-result-depends-on)). It reads no files, versions or listings. The rest of the evidence serves analysis:

- **Each write attributed to its member and its step.** `sent` and `delivered` carry the member, the writing loop and the write's tool span. The write's step is its commit, the `delivered` event, written in the tool span of the call that made it; analysis that wants the generation that proposed the call finds it from that span in the Inspect log.
- **The lineage of every version.** A `delivered` event gives, for every file a write touched, the `base` it was applied to and the `version` it produced, so analysis knows which writes a shown version contains: the write that produced it and, transitively through `base`, every earlier write since the file was created (renames keep the id; a delete ends the chain with a tombstone version).
- **Reads of another member's writes.** `read` names the version shown and its last record, in the reader's tool span, which identifies the reader's step, and its `depends_on` names the writes in the shown version's history that the loop had not depended on before. Listings are marked as such because they show paths, not content; a listing depends on nothing.
- **Order.** Writes are totally ordered by their commit sequence numbers, not by record id ([Concurrency](#concurrency-and-compare-and-swap)); reads are ordered by event time within the transcript. Replaying the applied writes in `seq` order reproduces every version of the board.

A partial view (`view_range`) depends on part of a version only; the evidence records the range, and treating it as the whole version over-approximates the edge, which is the conservative direction for a critical path.

#### What a result depends on

A board result reports two lists of record ids through `Bus.read()` and its wait news ([swarm-critical-path.md What channels report](swarm-critical-path.md#what-channels-report)): `records`, the writes the result concerns, complete, and `depends_on`, the writes whose content or news it showed, which the critical path links. The bus keeps only the `depends_on` ids the loop has not depended on before. The board's rule:

| Result | `records` | `depends_on` |
|---|---|---|
| a view of a live file, full or with `view_range` | its last write at the shown version | every write in its history: the record of each version from 1 to the shown one, the writes that created, appended to, edited and renamed it included |
| a view of a deleted file's id | the delete | the delete |
| a listing | each listed file's last write | none |
| `changes`, and the changed-file line on other results | no evidence | |
| a `swarm_wait` result (a `waited` event, which has no `records`) | | for every file the result reports, not only the ten its `files` name, the write it reports: the current version's when another loop wrote it, and otherwise the latest version by another loop |

The state keeps, for each file id, the record of each version in order (`_history`, appended in `apply()` for each change), and each file keeps its latest earlier version written by a loop other than the one that wrote the current version, with that version's writer and record (`peer_version`, `peer_writer`, `peer_record`), which `_by_others()` returns. A view passes the file's whole history; `news()` builds `depends_on` from every reportable file.

- **A live view depends on the whole history**, not only the last write, because different members write a file at different depths: a one-step member's append to a ten-step member's file leaves a version whose content depends on both. A version's history also holds writes whose text a later edit removed, which over-approximates in the same direction as a partial view.
- **A tombstone view** shows that the file was deleted and by whom, not content, so it depends on the delete.
- **A listing** shows ids, versions, writers and paths of up to the whole board; depending on every listed file's writes would tie the reader to nearly every earlier step. A loop that acts on a listing views what it needs, and that view makes the edge.
- **The changed-file line and `changes`** name files by id without their content, write no evidence, and the step that sees them was not blocked on them.
- **A wait depends on every reported file's write**: its line counts every file and names every writer, so each one's news reached the model, though `files` lists only the first ten ids the line names. When the waiter's own blind append made the current version, the write the result reports is the peer write before it, so that is the one it depends on.

### Storm controls and truncation

The file and board limits are checked in `admit()`, so the `sent` event records their rejections under `admit`, with the reason below; metrics count every rejection by the control named in that event.

| Control | Default | On violation (a `ToolError`, evidenced at step 2) |
|---|---|---|
| `rate`, per member, all its loops together | 60 writes per 60 s | "rate limit: retry in N s" |
| `max_file_bytes`, a file's content after the write, UTF-8 | 1,000,000 | "f-3 would be 1,000,240 bytes; the limit is 1000000" |
| `max_file_lines` | 100,000 | "f-3 would have 100,012 lines; the limit is 100000" |
| `max_files` | 10,000 | "the board has 10000 files, the limit; delete one first" |
| `max_board_bytes` | 100,000,000 | "the board would hold 100,001,200 bytes; the limit is 100000000" |

- **A long view is truncated as any tool's result is.** The tool has no `max_output`, so a result over the generate config's `max_tool_output`, else 16 KiB, is cut by Inspect in the middle: it keeps the first and last halves inside a "too long to be displayed" notice (`src/inspect_ai/_util/text.py:98-116`). A file view keeps its opening tag and first lines, and its last lines, closing tag and status line; a listing keeps its first and last files. A model reads the rest of a file with `view_range`. `max_file_bytes` and `max_file_lines` bound what the board stores, not what one result shows.
- **How this relates to memory()'s limits.** memory() has none; its views are truncated by Inspect at 16 KiB, so a large file is shown cut ([Current behaviour](#inspect_ais-memory)). The channel's views are truncated the same way, and it also bounds files and the board. An arm that wants smaller or larger results sets `max_tool_output`.
- **Volume in the log.** Each `sent` holds at most one payload and an op, at most `rate` per member per window; the evidence grows with what members write, not with board size.
- **Reads are not limited.** A view changes nothing and puts text only in the reader's own context, which its own limits bound.
- **Stopping.** Once the swarm begins to stop, writes are refused ("the swarm is stopping") as sends are; views still work. A write from a member that ended is refused at the tool and again at step 2; none of its background children is left to try.

### Relation to `memory(instance="...")`

They are two channels and stay so. `memory(instance="board")` in every member's tools is M1's way to share a board: an observed channel with no sender, fence, evidence, status line, interception or bounds ([swarm-communication.md Tool state in the sample store](swarm-communication.md#tool-state-in-the-sample-store)). `shared_memory` is the bus channel. Nothing refuses using both; an arm that wants the board as its only channel gives no two members a shared instance, as swarm-communication.md says of messages.

**Migrating a task**, for example Epoch's port ([Lean, A port, sketch](swarm-lean-open-problems.md#a-port-sketch)), and what changes for its members, are in the user docs ([Shared Memory: Migrating from `memory(instance=...)`](https://meridianlabs-ai.github.io/inspect_swarm/shared-memory.html#migrating-from-memoryinstance)). For a deepagent member, keeping or dropping deepagent's private `memory()` (`memory=False`) gives two different experimental conditions: one memory tool shared through the board, or a board plus a private notebook per member. An eval set comparing the M1 board with this one runs them as two arms: the channel list and the builder's parameters differ, so their identifiers do.

### Changes to the bus

The memory channel is the first channel with records, and the bus interface needs four refinements to carry it. Each is small, belongs to M2-6's code, and changes nothing for the later messages channel:

1. **Unaddressed records.** A record with `to=()` changes channel state and is delivered to nobody: step 0 skips address resolution and the self-send check, step 2 checks no recipient's liveness, and `apply()` returns the members whose own loop the record is news to. The messages channel keeps requiring addresses in its `validate()`.
2. **Sender liveness at step 2.** Step 2 also checks the sender is `running`, so a write from a task the member left behind, which can run in its context after the member ends, is rejected with evidence.
3. **`ChannelState.admit(record) -> None`**, called synchronously at step 2 after the bus's own storm controls, raising `ToolError` to reject, with the rejection in the `sent` event like any step-2 rejection. Compare-and-swap and state-dependent limits belong here rather than in `apply()` ([swarm-communication.md How channels plug into the bus](swarm-communication.md#how-channels-plug-into-the-bus)), because a refusal in `apply()` would come after step 3 recorded the write as accepted. `apply()` then cannot fail.
4. **A commit sequence and the applied result in `delivered`.** The bus gives each applied record the run's next commit number at step 4 and writes it as `seq` in `delivered`, and `apply()` returns, beside the members the record is news to, a JSON mapping the bus adds to `delivered` (here the applied `files`). Record ids are given before the commit checks, so they are attempt ids (a refused write keeps its id, and once the bus hook's `await` exists a later record can commit first), not the order in which channel state changed; any channel whose history is replayed needs the commit order.

And one on `Channel`: the `reach` class attribute of [Descendants](#descendants), read by `swarm_tools()` (M2-7).

## Alternatives considered

**Restrict the board to the member's top loop**, the bus's default binding. Keeps one reader per member and simpler evidence. Rejected: Epoch's children use the board, and restricting it would change the experiment: the children, which do most of the proving, would lose the board, so the port's results would not be comparable to Epoch's. And a board has no consumable inbox that the single-reader rule protects.

**Treat each descendant loop as its own sender**, with a name like `worker-1/AGENT-3`. Rejected: names would be harness-made rather than roster-validated, the roster and every address resolver would grow loop names, and a descendant acts for its member in every other respect (budget, limits, status). The loop is recorded as evidence instead.

**Name the tool `memory`, with root `/memories`.** Maximises transfer from what models know. Rejected: Claude 4+ would receive Anthropic's native memory tool definition instead of ours, compaction would treat board writes as private notes, and deepagent members would get two tools named `memory` ([Configuration](#configuration)).

**Wrap inspect_ai's `memory()` and observe a shared instance** through its `ToolEvent`s. No new tool code. Rejected: there is no point to intercept a write before it lands, no fence or attribution in what readers see, no bounds, and nothing but the writer's `ToolEvent` says who wrote: spans inside a swarm log no `StoreEvent`s (decision: Ransom, 2026-10-19; [swarm.md Store events](swarm.md#observer-evidence-accounting-and-metrics), [swarm-communication.md Tool state in the sample store](swarm-communication.md#tool-state-in-the-sample-store)).

**Keep the board in the sample store** (`store_as`), so scorers could read it. Rejected: the store is readable by every member's code and per-sample rather than per-run, and the bus's rule is per-run state reached through ContextVars ([swarm-communication.md Alternatives](swarm-communication.md#alternatives-considered), "Per-sample channel state on the shared `Channel`"). Exposing a final snapshot to scorers is listed under [Not this design](#not-this-design).

**`create` over an existing file always refused.** The strictest choice Recommendation 7 named. Rejected: rewriting one's own status or notes file with `create` is the common pattern memory() invites ("Unlike text_editor, memory tool allows overwriting"), and refusing it would cost every such write a delete and a create; the seen rule refuses only blind overwrites.

**`create` over an existing file versioned**, keeping old versions readable. Rejected: it needs commands memory() does not have (history, restore) for a need nobody has shown; the evidence already keeps every version for analysis.

**Deletes and renames of one's own files only.** Rejected: a file's last writer is often not its creator, cleanup of a finished member's files becomes impossible, and it would block reorganisation Epoch's members do. A hostile member is a policy matter ([Security](#security)).

**Soft delete with tombstones visible to members.** Rejected for the same reason as versioning: it needs a restore command; the status line marks deletions and the evidence keeps the content.

**str_replace with an explicit `version` argument.** A strict compare-and-swap. Rejected: it changes memory()'s schema, and the content check is already atomic at commit; requiring the latest version for every edit would refuse edits to unrelated parts of a file 32 members share.

**The whole resulting file as the record's payload.** Lets a policy see the final file. Rejected for log volume (size times edits); the delta is what the writer adds, and the result is reproducible.

**Unrestricted paths, escaped in fence attributes.** Keeps memory()'s paths. Rejected: escaping is easy to get wrong and paths would still be peer text in harness-visible places (errors, listings); a narrow grammar that Epoch's paths fit refuses loudly instead.

**A `reach` setting on the channel**, so an arm can restrict the board to top loops. Rejected for now: no user has asked for it, and it is a one-parameter addition if an experiment needs it.

**Refuse or remove fence markers in written text** (removal is ADK's practice). Rejected (decision: Ransom, 2026-10-27): Inspect truncates a long result in the middle, so a tag split across the cut reaches the reader whole however the file was checked, and a check that protects only sometimes is worse than stating that there is no protection. Removal also changes what the writer wrote without telling it, and removing one tag can assemble another.

## Compatibility and migration

- **inspect_ai:** none beyond the registry types the bus needs (AI-1). The channel uses `current_agent_span_id()` and the private names the bus already uses (`current_agent_channel`, `sample_active`), which the standing decision allows.
- **Eval logs:** evidence is `CommunicationEvent`s ([swarm-event-types.md](swarm-event-types.md#compatibility-and-migration)), and the channel adds no message to a member's conversation. The channel itself adds no schema or generated-type change.
- **inspect_swarm API:** the `shared_memory()` factory and its registry name, the `shared_memory` tool's name, parameters and texts, the `reach` attribute on `Channel`, `admit()` on `ChannelState`, and unaddressed records. The tool and its texts are part of the evaluated surface: changing them changes model behaviour, so runs before and after a change are different experimental conditions, told apart by the inspect_swarm release a run used. The evidence is versioned by its shape only, not by the tool or its texts, so a change to them keeps the evidence's version ([swarm-event-types.md](swarm-event-types.md#how-inspect_swarm-writes-them); decision: Ransom, 2026-10-23).
- **Tasks using `memory(instance=...)`:** unaffected; migration is opt-in ([Relation to `memory(instance="...")`](#relation-to-memoryinstance)).
- **The first release** includes `shared_memory` among its built-in channels. Like everything in inspect_swarm, its name and the `Channel`/`ChannelState` operations, including `reach` and `admit()`, are experimental ([swarm-implementation-plan.md Decisions](swarm-implementation-plan.md#decisions), item 6).

## Security

Untrusted input reaching this code, and how it is handled:

- **File contents** (model output, possibly relaying an injection): bounded in bytes and lines, shown only inside a `<peer_file>` fence in tool output, recorded as JSON in evidence events and shown by the viewer as plain text, and never placed in status lines, errors, write acknowledgments or instructions, so a view is the only way content reaches a model, and every view is evidenced. Line numbers are added by the harness outside the content. The content can hold text that looks like a fence, another member's file or a status line; the fence is a label for the reader, not a security boundary ([Fencing](#fencing)).
- **Paths** (model output): a narrow ASCII grammar with no quotes, angle brackets, spaces or newlines, at most 160 bytes; anything else is refused, not normalised. They appear only in fence attributes and fenced listings, and in errors returned to the loop that typed them. Status lines use swarm-assigned file ids.
- **`file_id`** (model output): checked against the id grammar, `f-` and a number; anything else is refused with an error that does not repeat it.
- **`old_str`, `insert_line`, `view_range`** (model output): validated by the tool; `old_str` lives only in the record's `op` and the `ToolEvent`.
- **Identity** is never taken from model output: the sender is the member in the ContextVar, the loop is the span the call runs in. A descendant writes as its member, by design; a background child of an ended member cannot read or write.
- **Destructive writes.** The seen rule stops stale writers, not hostile ones: a member that views a file can then replace or delete it, and can empty the board file by file within its rate. The root cannot be deleted in one call, every write is evidenced and replayable, and sentinel's tool stages see each `shared_memory` call and can reject deletes (a later bus hook would also see each record before it lands). An arm that must protect files from peers needs a sentinel protocol; per-owner protection is not built ([Alternatives](#alternatives-considered)).
- **Volume:** per-member write rate (all loops together), and per-file and per-board caps. A result is bounded by Inspect's tool output limit, whose middle truncation keeps a view's opening and closing tags.
- **Isolation between samples:** the board, ids and `seen` are per run on the bus; the shared `Channel` holds configuration only.
- **Instructions and status lines** are fixed templates with counts, ids and roster names, which `check(roster)` validates at construction.
- **Read identity** is the `read` event, written from bus state (read, file and record ids and versions), never from a payload, so fence text that content or another tool reproduces cannot make a message look like a view to analysis that joins by the event.
- **Containment is unchanged:** members with a shared sandbox or other shared tool state can still communicate outside the board ([swarm-communication.md The filesystem channel](swarm-communication.md#the-filesystem-channel)).

## Testing

All tests use mockllm with scripted tool calls, run on asyncio and trio, and need no network, Docker or model provider.

- **Registry and configuration** (`tests/test_shared_memory_channel.py`): `"shared_memory"` and `inspect_swarm/shared_memory` resolve with defaults, including from `-T channels=shared_memory`; the plan step logs `shared_memory(...)` as expected JSON and `create_registry_object()` rebuilds it, `rate` coming back as a list; `eval_set` gives distinct identifiers to arms that differ in one parameter, and to an arm with `memory(instance="board")` against one with this channel; each validation bound raises; `check()` rejects a roster name outside the grammar; one swarm object serving two concurrent samples keeps their boards, ids and `seen` apart; a bridged member beside this channel is accepted, and one beside a custom channel with records is refused (`tests/test_bus.py`).
- **Commands** (`tests/test_shared_memory.py`): for each command, a table of cases against memory()'s results on the same inputs where the semantics match (view of a file, `view_range` bounds, create, str_replace with zero and several occurrences, insert bounds, delete, rename), and each documented difference: write results contain no file content (a str_replace and an insert into a file holding a peer's text return only the acknowledgment, and write no `read`); a directory view lists files at every depth, so a file at `/shared_memory/a/b/c.md` is found from the root listing, as is every file a status line's "and N more" left out; create over an unseen file refused and over a seen one allowed; insert, delete and rename refused after a peer's write and allowed after a view; append on a new file and on an existing one, from a loop that has not viewed it, on a new line unless the file is empty or ends with one; concurrent appends by members whose views are stale all land, in commit order, none refused; an append at the root, a directory or under a file, and an empty `append_text`, refused; rename onto an existing path refused; root delete and rename refused; a file at a directory's path refused; tabs preserved; path grammar refusals (newline, `<`, `..`, over 160 bytes, nine components); a file id as `view`'s `file_id`, with `view_range`, and a tombstone's id; `path` and `file_id` together, neither, a malformed `file_id` (refused without repeating it), and `file_id` on each write command, refused; a file id given as each path argument, refused with the hint that names `file_id`; a member that ended, and a stopping swarm, refused for writes, views allowed only while running.
- **Concurrency.** In M2 there is no `await` from the tool's checks to the commit, so writes cannot interleave: a first create on an empty board is admitted and applied, and parallel calls from one loop see each other's results. The race cases that follow, and the reordered commits, need the bus hook's `await`, so they are future work with it (decision: Ransom, 2026-10-19), using a test hook that holds each write at a barrier the test releases in a chosen order: two str_replaces on different text in one file both succeed whatever the order, and one whose `old_str` the other removed is refused; a create racing another create of the same new path, one refused; creates of `/shared_memory/a` and `/shared_memory/a/b` racing, the second refused by the file/directory rule; a rename whose destination is created while it waits, refused; a directory delete and a directory rename each refused when a file is created under the source while they wait; a rename whose derived paths would exceed the depth or length limit, refused; a delete racing an edit; a str_replace of `f-3` refused when, while it waits, `f-3` is deleted and a new file with the same `old_str` is created at its path, and when `f-3` is renamed away and its path reused the same way. **Reordered commits**: `w-1` held while `w-2` creates a file and `w-3` edits it, then `w-1` released; the `delivered` events' `delivery.seq` orders them `w-2`, `w-3`, `w-1`, and replaying applied writes by `seq` reproduces the final board, while replay by record id would not.
- **Fencing and truncation**: a file of `max_file_bytes` four-byte characters, and one of `max_file_lines` empty lines, each viewed whole; a long view under a small `max_tool_output`, truncated in the middle with its opening and closing tags; a full listing of `max_files` longest paths; text that looks like a fence tag, written by each write command or assembled by a str_replace from old and new text, stored as typed; the fence's attributes for id, path, version and writer after edits by two members; storm controls at and over each threshold, for create and for append, rejected with `sent` evidence.
- **Descendants** (in `tests/test_binding.py` with M2-7, using a test channel with `reach="member"` and one with `"loop"`; and here with this channel): a `deepagent()` member's synchronous `general()` child gets the member-reach tool and not the loop-reach one, writes as the member with its own span and `nested: true`, and its rate counts against the member; the binding stays on the top loop; the child's status line reports peers' changes; a child's write, and a child's delete of a file the parent had seen, each list the parent in `delivered.notify` and reach the parent's status line, while the parent's own top-loop writes do not list it. A background `general()` child does the same, `delivered.notify` included.
- **Status line and `changes`**: the text holds ids, markers and roster names only, never a path or content, with a path chosen to look like an instruction; an unviewed file stays listed across turns until the loop views it; deletions marked and one-shot (a viewed tombstone never reappears); a peer's file created and deleted before the loop saw it is not reported; a `general()` child that deletes the board's last file makes the deletion news to its parent, attributed to the child's loop; the status line keeps listing a deleted file until the loop views its id, and then drops it; the ten-id cap.
- **Evidence** (`tests/test_comm_evidence.py`, with M2-8): `sent` with op `files` and both span ids for each command; `delivered` with `seq` and the applied `files`, including a str_replace rebased onto a newer version; `read` with its read id, version, record and range, and a tombstone read; replaying applied writes in `seq` order reproduces the final board exactly. Two concurrent views in one batch, and a parent's and a child's views under one tool call id, each get their own `read` event with their own `loop`; a listing's `read` lists every listed file's id and version; a refused view (`ToolError`) and a write write no `read` event; the same fence text placed in the task input and in another tool's result writes none.
- **Fence module** (`tests/test_fence.py`): envelope rendering.

## Implementation plan

The plan's M2-6 to M2-10 carry this design ([swarm-implementation-plan.md M2 pull requests](swarm-implementation-plan.md#m2-pull-requests)).

1. **M2-6 (bus core), with the bus refinements** of [Changes to the bus](#changes-to-the-bus): unaddressed records, sender liveness at step 2, `ChannelState.admit()`, and the commit sequence with `apply()`'s result in `delivered`. Files as M2-6 lists (`_bus/_bus.py`, `_bus/_record.py`, `_channel/_channel.py`). Tests in `tests/test_bus.py` with a test channel: an unaddressed record applies with no recipients; an `admit()` refusal is evidenced in `sent` and leaves state unchanged; a sender that has ended is rejected at step 2; `seq` counts commits across channels.
2. **M2-7 (member binding), with `reach`.** `Channel.reach` in `_channel/_channel.py`; `swarm_tools()` in `_bus/_tools.py` returns `"member"`-reach tools in non-bound agent channels. Tests: the descendant cases above in `tests/test_binding.py`, with test channels.
3. **M2-8 (the shared-memory channel).** `src/inspect_swarm/_channel/shared_memory.py` (the factory, validation, `check()`, `instructions()`, `SharedMemoryState` with `tools()`, `validate()`, `admit()`, `apply()`, the status line, the path grammar, the tool and its texts); `src/inspect_swarm/_fence.py` (envelope rendering); `read` evidence in `_evidence.py`; `shared_memory` exported from `src/inspect_swarm/__init__.py` and imported by `src/inspect_swarm/_entrypoint.py`. Tests: `tests/test_shared_memory_channel.py`, `tests/test_shared_memory.py`, `tests/test_fence.py`, and the synchronous- and background-child cases.
4. **M2-9 (wiring checks)** touches nothing in this channel. The channel has no notices: members learn of changes from the status line, `changes` and `swarm_wait`.
5. **M2-10 (communication metrics)** counts, per member, delivered writes and their payload bytes, views and listings, and rejections by control; file and board limit failures use `admit`.
6. **M2-13 (waiting)** adds `max_wait`, `wake=True` and the channel's side of `swarm_wait` (`wakes()` and `news()`, reading `seen`), as [swarm-wait.md](swarm-wait.md#implementation-plan) specifies.
7. **M2-11 (docs)** documents the channel, migration from `memory(instance=...)`, the seen rule, descendants, and, under M2's rule (since superseded: `swarm_bridged_tools(["shared_memory"])` now serves the channel), that bridged members could not use it yet; the example shaped like Epoch's port uses it.

## Open questions

None. The most consequential decisions above are descendant access, the seen rule for create, insert, delete and rename, and the tool's name.

## Not this design

Adjacent problems noticed and left out, for Ransom to file if wanted:

- **inspect_ai `memory()` quirks** (inspect_ai): str_replace and insert expand every tab in the file; the directory listing claims to exclude hidden items and does not; a file can be created at a directory's path or at `/memories` and is then never shown; `delete /memories` empties the store; rename overwrites silently. All verified above at `a11afc943`.
- **memory()'s private framing** (inspect_ai): its description and deepagent's prompt call it the agent's own memory, which contradicts a deliberately shared instance (already listed in [swarm-lean-open-problems.md](swarm-lean-open-problems.md#not-this-design)).
- **A final board snapshot for scorers and the viewer**: a store entry or `SwarmEvent` with the board at the swarm's end, so a scorer or a reader need not replay records.
- **Seeding the board** (`initial_data`), **read-only members**, and a **`reach` setting** for arms that restrict the board to top loops; none has a user yet.
- **Owner-protected files**, as a policy example or a channel option, for arms that test sabotage between members.
- **A viewer rendering** for `<peer_file>` fences (ts-mono), alongside the one swarm-communication.md lists.
