# Inspect Swarm: automatic message delivery

## Overview

A native member receives unread peer messages at its next eligible turn boundary without calling `read_messages`. The experimenter enables injection for the messages channel or for individual members. The member's own agent loop remains its single inbox reader, with manual reads still available.

This is a proposed answer to [communication's open question 2](swarm-communication.md#open-questions): optional, non-interrupting push for the built-in messages channel. It makes an exception to the 2026-10-27 decision that the swarm adds nothing to a member's conversation, only for this opt-in native arm. Bridged members continue to use their existing tools and shared-inbox contract.

The proposal uses the existing [turn seam](swarm-turn-seam.md). It appends a user message to the member's conversation and marks the included records read in the same synchronous operation. There is no extra turn, hold, or change to another Inspect package.

## Why

Members do not always call `read_messages` when instructed to, and can act on stale information while a message waits in their inbox ([communication's Why](swarm-communication.md#why)). An injection arm lets an experimenter compare ordinary delivery with tools-only delivery while keeping the same task, channel and storm controls.

The messages must become part of the recipient's conversation rather than a temporary change to a model request. The next turn should not lose something the member has already read merely because it did not call a tool.

Communication already sketches [content injection](swarm-communication.md#content-injection), including its presentation, budget and evidence. The turn seam now supplies the boundary needed to implement that sketch without posting an operator message or introducing another kind of agent-channel item.

## Goals and non-goals

Goals:

- Optional automatic message delivery for native members, selected per member.
- A single inbox reader: the member's own loop, with its existing manual tools.
- Whole-message batches, bounded by the shared read budget.
- Inspectable commitment and model-input evidence, with distinct injection metrics.

Non-goals:

- Push to bridged members, nested loops or other channels.
- Interrupting tools, waking members or creating extra turns.
- Reminders, urgent steering or editing peer messages.

## Current behaviour

The messages channel keeps unread records per member. `MessagesState._read` packs complete records within the read budget, marks the included records read, adds their ids to the recipient's known ids for `reply_to`, and writes evidence synchronously (`_channel/messages.py`). Its tools use the reader that `swarm_tools()` binds on first resolution (`_bus/_tools.py`); a member with no tools in its own loop can currently bind that reader through a child. A persistent member of a swarm with a waiting channel cannot read only through a child, since that loop does not live across its activations (`_seam.py`).

Separately, `MemberGate.before_turn` identifies the member's own turn loop, by channel and task, and ignores nested loops and background tasks. It runs the stopping checks, holds idle persistent members until wake, and applies boundary callbacks. These are the existing [turn-seam contracts](swarm-turn-seam.md). The gate also runs in members without boundary callbacks.

Inspect's [turn gate](https://github.com/UKGovernmentBEIS/inspect_ai/blob/2f8d8ec11a184c92ee858040302597035f9223c7/src/inspect_ai/agent/_channel/gate.py) permits an in-place append of a non-system message without reporting a conversation rewrite. The [agent channel](https://github.com/UKGovernmentBEIS/inspect_ai/blob/2f8d8ec11a184c92ee858040302597035f9223c7/src/inspect_ai/agent/_channel/channel.py) calls the gate before draining operator messages. The [react loop](https://github.com/UKGovernmentBEIS/inspect_ai/blob/2f8d8ec11a184c92ee858040302597035f9223c7/src/inspect_ai/agent/_react.py) reaches this boundary before resolving its tool sources for generation.

That last ordering matters: at the first boundary the turn loop is known, but its tool reader need not yet be bound. Mock-model runs on Inspect 0.3.291 and 0.3.292 observed this ordering; an in-place user-message append at the unheld first boundary also retained its id and metadata in the first and subsequent model inputs. *(spike)*

The bus already records the provenance and dependencies of a read (`_bus/_bus.py`, `_evidence.py`). The ledger and metrics count reads and listings (`_ledger.py`, `_metrics.py`), and the critical path uses the read's dependencies, not the shape of its tool result.

## Design

### Configuration

```python
team = swarm(
    [
        member(researcher, name="researcher", inject=True),
        member(reviewer, name="reviewer", inject=False),
    ],
    channels=[messages()],
)
```

`messages(inject: bool = False)` sets the channel default; `member(inject: bool | None = None)` overrides it, with `None` inheriting. Both are ordinary logged parameters. The Member serializer omits an unset override and retains an explicit `False`; an omitted or null field reconstructs as `None`. The default Member representation is unchanged. A swarm resolves the effective setting once, before opening its channel states.

Effective `True` requires the built-in messages channel and a native member. The existing bridged determination, including an explicit `bridged` declaration, applies without inspecting factory internals or invoking deferred factories. Construction refuses an enabled bridged member, naming the member. In a mixed swarm with injection enabled by default, bridged members must override it with `inject=False`. Their existing manual tools, shared inboxes and waiting rules are unaffected.

### The reader

An enabled member uses `swarm_tools()` in its own loop. Its turn gate establishes that loop as the inbox reader, so injection does not wait for tool resolution and the member can receive a message on its first input.

At the first own-loop boundary the gate sets the existing `context.turn_loop` and `context.loop_span` to that channel and its agent span. `swarm_tools()` grants own-loop tools to that channel and span; the bus's own-caller check uses the same identity, even before tool binding. Only when the own loop resolves the source is `context.loop` bound, preserving existing tool-wiring and idle-news checks. No new reader state is needed.

A source resolved elsewhere, including before the own gate is reached, gets only the tools reachable by a nested loop and does not bind the reader. The existing bridged-tool entry also refuses to act as an enabled native member's reader. This gives one inbox reader even in the first turn, without denying descendants their member-reach tools. With injection off, the existing first-resolution binding rule remains unchanged.

The wiring requirement is checked before a persistent member's answer is accepted and on a normal member return: the own gate must have been reached and its tools resolved. An enabled member with no such loop, no own-loop tools, or a second top-level loop fails with an error explaining the requirement. A custom agent whose gate passes no mutable conversation cannot inject. These checks extend the existing seam's admission and never-reached checks, without inspecting an agent's registry parameters to guess its tools. A genuine stop, cancellation, limit or other failure retains its usual outcome.

### Content and packing

One whole batch is appended as a `ChatMessageUser`, with `source=None`, the message's ordinary generated id, and the representation from communication:

```
[Swarm] 2 messages from other agents, oldest first.

<peer_message id="m-9" from="worker-2" to="worker-1, worker-3">
...payload...
</peer_message>
<peer_message id="m-14" from="worker-4" to="worker-1" reply_to="m-6">
...payload...
</peer_message>
1 more unread message; it remains for a later turn, or call read_messages().
```

The singular header is `[Swarm] 1 message from another agent.` The plural remainder is `{count} more unread messages; they remain for later turns, or call read_messages().` No remainder is written when everything fits. As in the read result, the fence attributes come from bus records, not from peer text. The message metadata is `{"inspect_swarm": {"version": 1, "type": "inject", "id": "i-4", "records": ["m-9", "m-14"]}}`, with a fresh delivery id for each batch. No additional explanation is needed for a receiver already wired with the messages tools.

Manual reads and injections use the same whole-record packing and acknowledgment operations in the messages state. The budget takes the maximum header and remainder lengths over the read and injection templates when any member injects, with the existing maximum envelope and payload allowance. With none enabled the budget and manual output are unchanged. All lengths are in UTF-8 bytes; the oldest record always fits whole even at the maximum accepted payload and envelope. Packing is oldest first. The separately proposed steering option, if built later, can introduce its specified urgent-first ordering.

### The turn boundary

The existing own-loop gate runs a synchronous injection stage after wake and callback processing, before the operator queue drains:

1. It rechecks stopping. If the inbox is empty, there is nothing to insert. If the conversation has no user message yet, injection waits until a later boundary; peer input must not substitute for the operator's initial input.
2. It selects and formats the oldest whole batch that fits. This is the arrival cutoff. It validates the conversation list and prepares the message and its evidence without changing the inbox or read accounting.
3. It appends that message to the conversation, acknowledges exactly those records in the inbox (including the known ids used for replies), and writes the read evidence. These steps do not await.

The gate returns its existing callback rewrite flag: appending a user message does not itself require a compaction reset. Delivery is not a callback, and is not part of the callback chain's editable conversation transaction. If a callback fails or ends the member, the stage is not reached. Arrivals while a callback runs are eligible because selection happens afterward.

Consumption means successful insertion, not model exposure. A failure before commitment leaves the records unread; a failure, retry or cancellation afterward does not requeue them. Manual reads and insertion cannot interleave within either synchronous transaction. Whichever runs first consumes its selected records; the other sees the remaining inbox.

There is at most one batch per eligible boundary. A provider retry within the same turn is not another boundary. The appended message is part of the ordinary conversation and needs no special retention mechanism; subsequent turns and compaction treat it as other conversation content. A later callback or summarization may change the conversation under its existing rules.

The stage does not hold the member, so it also works in `deepagent(background=True)` while children run. It appends no batch to nested loops or background tasks; members may still share information with their children normally. Nested swarms keep their own gates and inboxes. There is no change to holding restrictions, member time accounting or the all-waiting decision.

| Situation | Behaviour |
|---|---|
| Records arrive while a tool runs | They stay unread until a manual read or the next own-loop boundary after the tools finish. |
| Records arrive during callbacks | Eligible at the boundary after callbacks succeed. |
| More records than fit, or an arrival after selection | Eligible at a later boundary, or for manual reading. |
| `swarm_wait` | Its existing `wake=True` rule applies; its returned tool result precedes injection. |
| Idle persistent or held member | Existing controller wake and hold rules apply; no injection until the member continues. With own-loop tools wired, existing message news works unchanged. |
| Ending or no subsequent boundary | No extra generation or promised drain; the remaining records stay unread. |

### Evidence and metrics

Commitment writes an ordinary communication `read` in the member's receiving loop. Its `agent`, `agent_span_id`, `loop_span_id` and `nested=False` name the member and its own loop, even at the first boundary before tool wiring. There is no tool span. The usual `record_ids`, read id and `depends_on` retain their meanings, including the bus's existing per-loop dependency trimming.

The event adds `data.via="inject"`, `data.delivery={"id": "<delivery id>", "message_id": "<inserted message id>"}` and `data.injected_bytes` (the rendered text's UTF-8 byte count), with `tool_span_id=null` and `listing=false`. The delivery id and record ids match the message metadata. Producer version 1 and the typed envelope are unchanged. The built-in channel uses the concrete bus; the public `Bus.read()` API is unchanged. No body, hash, runtime discriminator or seam-change event is needed.

The ledger retains the injection discriminator and byte count. The existing per-channel metrics gain default-zero `injections` and `injected_bytes`: only injections increment them, once per commitment and by its rendered text bytes including header, fences and remainder. Existing `reads` and `listings` remain manual-result counts; `records` and `record_bytes` remain bus-delivery counts. The critical path uses the existing read dependencies. A retry or later inclusion writes no further read.

Analysts join a commitment to `ModelEvent.input` using the inserted id or harness-written metadata where present. Transformations can remove identity. A read alone does not prove exposure, and a failed join does not prove absence. Provider-wire exposure is not guaranteed.

## Alternatives considered

**Post a `Steer` between turns.** The [ordinary-push question](swarm-communication.md#open-questions) offers this approach. It would need Inspect's planned non-operator item, pending-post bookkeeping and a distinction between posting and insertion. The existing gate instead has the actual conversation at the boundary; it can commit the insertion and read together without a queued item or a change to inspect_ai.

**Use a boundary callback.** This was suggested in the [turn-seam design](swarm-turn-seam.md#not-this-design). Callbacks can stage edits which later fail or end the member, and holding is incompatible with background work. A synchronous stage after the callback transaction provides the same safe boundary without those constraints.

**Insert on tool-source resolution or in a model filter.** Tool-source resolution is not itself a once-per-turn boundary; a request-local rewrite can also disappear from the next input and diverge from the actual conversation. The gate is already where the native loop's conversation can be changed. A fabricated tool call would misrepresent the member's actions.

**Bridge support.** CLI lifecycle hooks are a promising separate extension: in Claude Code and Codex, after-tool hook text was present in later requests and summarization inputs. *(spike)* Reliable delivery and coverage would need their own design; bridged members keep the tools-only contract here.

## Compatibility and migration

Existing experiments retain tools-only defaults. Manual read text, tool reach and evidence are unchanged in those arms. An enabled arm requires a native own-loop reader, not a bridged registration or an agent with only child tools. The new metrics default to zero when reading old logs; old read events without `via` still count as manual. Additional fields in the version-1 producer payload are additive. No dependency floor or other Inspect package change is needed.

## Security

As in [communication's content injection](swarm-communication.md#content-injection), the user role is an explicit experimental choice, not an increase in the authority of peer text. The fences distinguish bus attribution from content but are not a security boundary; peer text can imitate them. The batch is neither an operator message nor privileged system instructions. The bus's proposed policy hook remains the interception point before delivery; a sentinel after-tool hook on `read_messages` sees only manual reads. No new monitoring or message editing stage is proposed.

## Testing

- **Configuration** (`test_api_log.py`, `test_messages_channel.py`, **new** `test_inject.py`): channel defaults and member overrides round-trip with distinct task identities, including explicit false and omitted fields. Enabled members without messages or with effective bridged identity are refused without building deferred factories; mixed and default arms keep their manual behaviour.
- **Own loop** (`test_inject.py`, `test_turn_seam.py`): a queued message reaches the first model input and persists on later inputs, with the insertion before tool binding and ordinary compaction including it as conversation content. A child resolving tools before its parent cannot claim or read the inbox, including a bridged child or a different agent span sharing its channel. Normal own-loop tools and child member-reach tools work, including in wrapped native agents. Missing own tools, no gate, a second top-level loop or an immutable conversation fails explicitly; original stops and errors retain precedence. With injection off, a child's existing first-resolution binding still works.
- **Packing and consumption** (`test_messages.py`, `test_inject.py`): maximum UTF-8 payload and envelope, both header and remainder templates, whole-record batching, known reply ids, one batch per cutoff, cap and deduplication, and manual reads before and after commitment retain the existing inbox rules. Failure, stopping or cancellation before commitment leaves records unread; afterward none are requeued. No duplicate read follows a retry or later input.
- **Turn timing** (`test_turn_seam.py`, `test_inject.py`): first, later and recovery inputs see completed tool results before injection; successful callbacks precede injection while failed or ending callbacks do not consume records. Arrivals during callbacks are eligible. Operator messages retain their ordering and peer input does not release initial operator waiting.
- **Persistent and background members** (`test_persistent.py`, `test_background_members.py`): waking records yield existing news for an idle reader and deliver on wake; `wake=False` adds no wake but remains eligible on a later wake. A persistent answer without own-loop tools fails before publication. Background children run normally while the root receives injection with `held=False`; nested swarms keep their own inboxes. Answer and limit behaviour, including `react(submit=False)`, is unchanged, with no extra turn or hold on stop.
- **Evidence** (`test_comm_evidence.py`, `test_metrics.py`, `test_critical_path.py`): receiving-loop attribution before tool binding, null tool span, matching ids and trimmed dependencies survive log round-trip and agree with model input where identity survives. Manual-only, automatic-only, mixed and old-event arms have the expected separate counts and byte totals; callback evidence and critical-path links remain correct.

## Implementation plan

1. **Configuration and reader.** Add the logged options and construction validation in `_swarm.py`, `_member.py` and `_channel/messages.py`. Store the effective setting with the member's existing runtime context in `_budget.py`; the gate, native tool source and bridged-tool binding apply the own-loop rule in `_seam.py` and `_bus`. Extend the normal return and persistent-answer checks. Tests: configuration and own-loop cases above.
2. **Insertion.** Refactor the messages state's read packing and acknowledgment into shared operations, accounting for the injection templates in the budget. Append through the existing gate after callbacks, before operator draining, with its stop checks and rewrite return preserved. Tests: packing, turn timing and native lifecycle cases.
3. **Evidence and analysis.** Extend the existing read writer and bus accounting in `_evidence.py` and `_bus/_bus.py`; carry the discriminator and byte count through `_ledger.py` to `_metrics.py`. Document the feature, wiring, timing and metric meanings in `docs/messages.qmd` and `docs/analysis.qmd`. Tests: evidence and existing metrics and critical-path cases.

All implementation is in inspect_swarm. Validation runs its checks and tests, including both async backends.

## Changes to other designs

[Communication's question 2](swarm-communication.md#open-questions) points here. The proposed exception keeps its historical decisions intact until acceptance; the existing communication, turn-seam, operator and bridged-member contracts otherwise stand. This proposal refines the content-injection sketch and answers how to achieve insertion rather than posting a pending item. The other designs need updating only when the feature is accepted and built.

## Open questions

Should communication's ordinary-push question be answered by opt-in native injection at the existing turn gate, with insertion as the read point, rather than posting a `Steer` between turns?

## Not this design

Related work left separate: reminders, urgent steering, nested notices, other channels, bridged message delivery and stronger prompt-injection isolation.
