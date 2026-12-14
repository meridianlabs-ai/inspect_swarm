# Inspect Swarm: limits and budgets

## Overview

A swarm takes its budget the way a single agent does: from the sample's own limits. By default `swarm(budget=Budget())` reads the sample's cost, token and time limits when it starts. Its cost and token caps are what the sample has left of those limits, so a swarm arm can spend what a single-agent arm under the same limit can; its time cap holds back 5% of the sample's time limit (the reserve), so that the swarm can stop and run its final step before the sample's time limit cancels it. Optionally, the budget can also be split into fixed shares per member, which makes the split an experimental condition to sweep. Each member may also have its own limits, as any agent run under `run()` does.

The swarm stops gently: each member is barred from starting another model call, members get a grace period to finish the calls they already have in flight, and only members still running after the grace period are cancelled. So nearly every call the swarm pays for is recorded. An explicit cost or token cap and the time cap each begin that stop when reached, and so does the controller when it decides the swarm is done. A derived cost or token cap begins no stop of its own; the sample's limit does. When the sample's own cost, token, turn or message limit is reached, the swarm holds that limit's error, stops in order, runs its final step, writes its record and ledger, and then raises the limit, so the sample ends on it as it would for a single agent ([Sample limits are held](#sample-limits-are-held) has the cases). Bridged members such as Claude Code are stopped the same way as native ones. Limit errors that belong to the swarm or to one member never escape the swarm. Every other error propagates as it would from any agent, and the sample's time and working limits still end the swarm by cancellation.

After the members stop, the swarm writes a ledger of what was actually spent, per member and in total, which is what arms are compared on. It also states when its totals are only lower bounds: when calls were cancelled in flight, attempts failed, models had no prices, or native compaction may have run unobserved. All of this is inspect_swarm code over Inspect's existing limit trees, with no inspect_ai change.

## Introduction

This is a deeper-dive design on one topic of [swarm.md](swarm.md), the high-level design: how Inspect's limits apply to a swarm and its members, how the swarm stops when its budget runs out, and how it records what was actually spent. It details swarm.md's [Limits and cost](swarm.md#limits-and-cost) and [Observer: accounting](swarm.md#observer-evidence-accounting-and-metrics), which link here.

It respects the decisions Ransom took on swarm.md (2026-10-07). Those that bear on this topic:
- inspect_ai limits stay soft, and nothing here depends on making them hard;
- inspect_ai internals may be used;
- Python 3.11+;
- M1, then M2, then the rest in any order;
- members share the sample's sandbox by default.

It builds on the sibling designs and uses their terms:
- [swarm-api.md](swarm-api.md), the `swarm()` API: `Budget` is a field of `swarm()`, member limits and `bridged` are fields of the `Member` record, and every argument must log faithfully. A **controller** (a `@swarm_controller` object) decides who starts and when the swarm is done. The **runtime**, inspect_swarm's fixed code, owns member tasks, limits, stopping, finalisation and the ledger. Where swarm.md says "the controller" for these, it means the runtime.
- [swarm-scoring.md](swarm-scoring.md): M1's final answer is `first`, which makes no model call. Verification, voting and `synthesize` come after M2 (decision: Ransom, 2026-10-08), and the sample's usage includes the task's scorer calls.
- [swarm-communication.md](swarm-communication.md): the bus and its storm controls are not Inspect limits, and a stop closes the bus first.

Nothing here depends on the ORBIT port ([swarm-orbit.md](swarm-orbit.md)).

Code references are to inspect_ai at `aa20052a`, the commit swarm.md cites, and to inspect_swe at `a54461e7`. The spikes below ran against inspect_ai `fccfb298`, whose only source change from `aa20052a` is in `log/_convert.py`, so the line numbers hold for both. The bridge's limit routing ([Bridged generations](#bridged-generations)) is cited at inspect_ai `3c753749`. Paths are relative to the inspect_ai root unless noted.

## Why

swarm.md settled the principles: a swarm-wide cap set the same way as a single agent's limit, caps as soft stopping rules, a realized-cost ledger for comparisons, an orderly stop with room for the final answer. It left the mechanics open, and checking them against the code turned up behaviour the high-level design did not account for:

- **Working limits behave unlike token and cost.** A nested `working_limit()` is never checked, and the sample's working time collapses when members wait on each other's model connections.
- **A cap's error does not always reach the member wrapper.** Background work ends alone on it, and agent code can catch it, so the cap must start the swarm's stop itself.
- **Cancelling members to stop them loses their in-flight usage.** A cancelled call records nothing, so the ledger can only mark it unknown.
- **Per-member attribution from model events missed native compaction** before inspect-ai 0.3.296 (inspect_ai#6939), and the ledger still cannot prove that no native compaction went unobserved.

Each of these changes what the swarm's budget code must do. The users who need it are the capability-scaling experiments (swarm.md's first user group): their comparisons rest on the cap being set the same way in every arm and on the ledger being right.

## Goals and non-goals

### Goals

- Define, for each Inspect limit kind (token, cost, turn, message, time, working), what it means for a swarm and for a member, and which the swarm accepts as a cap, a member limit or a split.
- One budget parameter whose default derives the swarm's cap from the sample's own limits, so a swarm arm and a single-agent arm differ only in the solver.
- A stopping procedure that keeps in-flight usage known where it can, bounds overshoot, and works the same for native and bridged members.
- An exhaustion policy: which errors the swarm recovers from, which it holds until it has stopped (the sample's own limits), which it propagates, and how.
- A final step that runs after every orderly stop, including one on the sample's limits, and a reserve of time for it before the sample's time limit.
- A ledger whose per-member figures cover everything a member's work spends, with stated coverage rules and claims.
- Budget splits (shared pool, equal shares, weights) as a sweepable task parameter.
- The interactions with deepagent subagents, bridged members, compaction, the bus (M2) and the later messages channel, verified against the code.
- The nodes that meter model calls the runtime and a controller make, which swarm-api.md and swarm-scoring.md leave to this design.
- No inspect_ai changes for limits or the ledger.

### Non-goals

- Hard limits, or reserving budget for calls in flight (decision: Ransom, 2026-10-07).
- Per-member waiting-time and latency metrics. They belong to the metrics work in M1 ([Metrics](swarm.md#observer-evidence-accounting-and-metrics)); this design says only why a working limit cannot stand in for them.
- Reconciling against provider billing.
- Message and storm budgets on the bus (the communication deep dive), and per-member scores (the scoring deep dive).
- Checkpoint and resume of a swarm's budget state ([Not this design](#not-this-design)).

## Current behaviour

This section covers only what the design depends on. Claims marked *spike* were checked by running code against inspect_ai `fccfb298` with `mockllm` returning 50 tokens per call; the scripts are summarised with each claim and become tests ([Testing](#testing)).

### Limit trees

- Each limit kind is a tree of nodes held in a ContextVar; a `with` block pushes a child of the current leaf (`src/inspect_ai/util/_limit.py:957-1003`). A task spawned inside the block copies the context, so it sees the same leaf. That is how a node opened around a group of members meters all of them, as swarm.md's spike showed.
- Token, cost and turn usage is recorded on the leaf and every ancestor. `check_limits()` checks every node of the three trees, root to leaf, and raises every exceeded node as one error, the earliest entered first (inspect_ai 0.3.295, inspect_ai#6886).
- `apply_limits()` (used by `run()`) catches a `LimitExceededError`, bare or grouped, only when it covers every limit the error holds: each is one of the limits it applied or was entered inside its scope (`limit_scope_marker()`, `entered_inside()`). Everything else propagates (inspect-ai 0.3.296).
- Every `Limit` object is single-use: entering it twice raises `RuntimeError` (`_limit.py:141-147`). deepagent copies its subagents' limits per dispatch for this reason (`src/inspect_ai/agent/_deepagent/agent_tool.py:559-560`).
- A node's limit can be changed while it is open through its `limit` setter, without a check (`_limit.py:1066-1074`, `:1237-1245`). The next check uses the new value.

### Each limit kind

| Kind | Recorded | Checked | Below the sample |
|---|---|---|---|
| token | after each completed call, before the check (`src/inspect_ai/model/_model.py:3082-3089`) | before dispatch with `>=` (`_model.py:3036-3044`, called at `:1570` and on each attempt at `:1625`), and after the call with `>` | Works. A reached limit refuses every later dispatch in its subtree. |
| cost | after each completed priced call, before the check | in one check with the token and turn limits: before dispatch with `>=`, and after the call with `>` (inspect_ai 0.3.295, inspect_ai#6886) | Works. A call that crosses limits in several trees raises one error holding all of them, the earliest entered first (`LimitExceededError.limits`). While a cost limit with a value is active and cost is not suspended, Inspect refuses a call to a model with no cost data before dispatch (`UnmeteredCallError`, inspect_ai#6922). |
| turn | once per generation, before the check | as cost | Works. `turn_limit(N)` allows N generations and refuses the next one before dispatch. |
| message | not recorded | the leaf only, against the calling conversation's length (`_limit.py:743-757`, `:1336-1357`), before each generate with `>=` (`_model.py:1027-1029`) and on every append to an `AgentState` or `TaskState` message list (`src/inspect_ai/util/_limited_conversation.py:8-24`) | Per conversation. A member's own `message_limit` replaces the sample's for that member; a node above the members is never checked when members have their own. |
| time | wall clock from entry | a cancel scope with a deadline; on expiry everything inside is cancelled and the error is raised where the `with` was opened (`_limit.py:1384-1436`) | Works. Calls in flight are cancelled. |
| working | waiting time is reported by whichever task ends a sample-wide wait, into that task's working node and its ancestors (`src/inspect_ai/_util/working.py:41-48`, `:88-113`) | only by `monitor_working_limit()`, which polls the sample's root node once a second from the sample's task group (`_limit.py:912-947`, `src/inspect_ai/_eval/task/run.py:2824`), and at checkpoint resume | **Never enforced.** *Spike:* `run(agent, limits=[working_limit(0.5)])` ran six 0.2-second calls (1.2 s) and returned no error. |

Two more facts about working time:

- **It collapses under contention.** Sample waiting time counts wall clock during which *at least one* task waits for a connection, counting overlaps once (`_util/working.py:88-113`). *Spike:* three members sharing `max_connections=1`, five 0.2-second calls each, ran for 3.04 s of wall clock and logged 0.19 s of working time; one member alone logged 1.32 s of 1.40 s. A sample `working_limit` therefore barely advances while members queue for connections.
- **A sample working limit ends the sample by cancellation.** The monitor calls `ActiveSample.limit_exceeded()`, which cancels the sample's task group (`src/inspect_ai/log/_samples.py:432-440`); the runner records the limit (`run.py:2894-2922`). Code inside the sample sees only a cancellation.

### Overshoot and connection slots

- A call takes a connection slot before its first pre-dispatch check (`_model.py:1059-1068` acquires the slot around `_generate`, which checks at `:1570` and `:1625`). A call waiting for a slot is checked only once it holds one, so once a token or cost limit is reached only calls already holding a slot can add to it.
- So a token or cost node is overshot by at most the calls holding a connection slot when it is reached. The number is at most the model's configured maximum connections (`max_connections`, or the adaptive controller's maximum, not its current ceiling: a resize can leave calls admitted under a higher ceiling still running, `src/inspect_ai/util/_concurrency.py:97-111`), which every sample shares, summed over the models the swarm uses. This holds for token nodes, for the swarm's cost cap ([Swarm nodes](#swarm-nodes)) and for Inspect's cost nodes, which are checked after each call with the token and turn nodes ([Each limit kind](#each-limit-kind)). Native compaction, below, has slots of its own.
- `Model.compact()` (native compaction) uses a separate pool of 10 slots per model and checks token and cost limits before each provider attempt. Only native compactions already dispatched when the limit is reached can add to it; count that pool separately when bounding overshoot.
- *Spike (overshoot):* three members of 0.05-second calls under a 1,000-token swarm node finished at 1,050 tokens.

### Limit errors inside tools and handoffs

- A tool call and a handoff own the limits entered inside them, any message limit (it measured the call's own conversation) and any limit with no `source` (`owned_by_call()`). A `LimitExceededError` holding any other limit leaves the call or handoff at once instead of becoming a `limit` tool error, so a token, cost or turn node of the swarm, or a sample limit, reached by a tool's model call ends its owner (inspect-ai 0.3.296, inspect_ai#7101). A tool call's parallel limit errors are combined into one error, and the call owns the combined error only when it owns every limit in it ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)).
- So a limit reached by a synchronous deepagent subagent (which runs inside deepagent's `agent` tool), or by any tool that calls a model, reaches the member wrapper at once, unless the subagent's own `limits` own it.
- Background work started inside a tool is not the tool call's: its errors reach the member's background owner ([Stopping](#stopping), Background work).

### Bridged generations

- `sandbox_agent_bridge()` starts the model service task inside its own task group, which is created inside the bridged agent, so bridged generations run in the member's context and see its limit nodes (`src/inspect_ai/agent/_bridge/sandbox/bridge.py:234-306`; inferred from the code, not run, since it needs a sandbox).
- A `LimitExceededError` from a bridged generation is answered to the CLI as an error reply, and the bridge keeps every limit its generations reach, raising them as one error, the earliest entered first, once the bridged agent has unwound or returned (`SandboxAgentBridge.generation_limit`, inspect-ai 0.3.296, inspect_ai#7158). It raises that error in the agent's own task, bare, in place of the error the CLI exited with. A cancellation from an enclosing scope that is pending then is delivered first, so the hard stop still arrives as a cancellation.
- Once a limit is kept, every later request (a CLI retrying after its error reply) gets the kept error's reply with no model call, compaction included; its pre-dispatch check runs first, so a retry after another limit has also been reached adds that limit to the kept ones. The kept error is checked only when a request is admitted. A request admitted earlier goes on: each of its provider calls, a generation or a native compaction, refuses a reached token, cost or turn limit on its own path before dispatch, but not a kept message limit, so a shorter conversation can still dispatch. Approval, review and in-process sentinel calls, which Inspect makes with cost, token, turn and working limits suspended, skip this guard: one pending in a request already in flight still calls its model after the bridge keeps a limit. Cost, token, turn and working limits neither charge nor refuse these calls. Message and time limits remain active. A bridged host tool called after the bridge keeps a limit runs no tool and answers with the kept error; one already running goes on, and its model calls check their own limits in the same way.
- So a limit reached in a bridged generation reaches the scope that applied it as a native agent's does: `run(claude_code(), limits=[token_limit(N)])` returns the limit error, and a swarm node's or a sample limit's error reaches the member wrapper, with the rare differences in [Interactions](#interactions), Bridged members.
- A limit reached in a bridged host tool call is answered to the CLI as a `limit` tool error. When the call does not own it, the bridge also keeps it, so it reaches its owner once the agent has unwound.

### What the nodes record

- `record_and_check_model_usage()` prices a call and stores the cost on its `ModelUsage` *before* recording it into token nodes (`_model.py:3064-3066`, `:3082`). A token node's accumulated `ModelUsage` therefore carries the cost of every call it recorded, including one that then trips a token limit. *Spike (before inspect-ai 0.3.288, when a call that tripped a token limit was not recorded into cost nodes):* at 1,050 tokens of overshoot the swarm's cost node read \$1.00, while the per-member token nodes' `ModelUsage.total_cost` summed to \$1.05, equal to the sample's `model_usage`.
- `ModelUsage.__add__` treats a missing cost as absent, so a sum that includes an unpriced call still has a number (`src/inspect_ai/core/_model_output.py:41-66`). A sum cannot say whether it is complete.
- Response-cache hits return before any usage is recorded (`_model.py:1537-1564`), so nodes count only newly incurred usage.
- Approval, review and in-process sentinel model calls run under `suspend_limits()`, which suspends cost, token, turn and working limits (`src/inspect_ai/approval/_apply.py`, `src/inspect_ai/review/_apply.py`, `src/inspect_ai/_sentinel/_dispatch.py`). They are missing from every token, cost and turn node, and recorded only in the sample's `model_usage`.
- `suspend_cost_limit()` alone records a call's tokens in the token tree but its cost in no cost node (`record_model_cost()` returns early).
- Native compaction records usage through the same path. From inspect-ai 0.3.296 (inspect_ai#6939) each attempt also has a model event with `origin="compaction"`, opened at invocation and completed with its usage, error or cancellation; a provider that cannot make the request makes none and records no event. Summary compaction is an ordinary `model.generate()` (`src/inspect_ai/model/_compaction/summary.py:124`), so it has a model event, counts as a turn, and checks the message limit against the summarisation input. `CompactionAuto` (deepagent's default) falls back to summary compaction when native compaction raises any exception, a limit error included (`_compaction/auto.py:102-112`).
- A call cancelled in flight records nothing and leaves an error event with no usage (`_model.py:1658-1674`). A native compaction cancelled in flight leaves an error event with no usage, as a generation does. A successful response whose provider reported no usage records nothing either (`_model.py:1733-1736`).
- `record_model_cost()` is called only for priced calls (`_model.py:3092`), so cost nodes never see unpriced ones. Token nodes see every recorded call, priced or not, one `ModelUsage` at a time, before it is summed.
- *Spike (soft stop):* three members of 0.1-second calls ran under a common `token_limit(None)` node. After 0.35 s the node's limit was set to its current usage (300 tokens, 9 calls started). Each member raised the node's error at its next call. The 3 calls in flight completed and were recorded (450 tokens, equal to the sample's usage), and nothing was cancelled.

### How errors reach the runner

- anyio task groups raise an `ExceptionGroup` even for one failure; `collect()` (`inspect_ai/util/_collect.py`) unwraps a single one.
- The runner records an escaping group by its first leaf: when that leaf is a `LimitExceededError`, it combines the group's limit leaves into one error and records it as the sample's limit, whatever its source; otherwise it records the error. A bare `LimitExceededError` is recorded as the sample's limit, whatever its source. A swarm cap error that escaped would be logged as a sample limit. A bare `TerminateSampleError` is recorded as a limit of type `operator`, not as an error. When the solvers return, it also records a sample token, cost or turn limit that is exceeded, so a sample limit that agent code caught is still recorded; it does not check message limits, nor a limit reached exactly.
- Inspect guarantees a runtime, for work in tasks it owns, that a sample token, cost or turn limit reached by any of its agents' calls, native or bridged, in a tool, handoff, subagent or filter, reaches it as a `LimitExceededError` holding the sample's node; that while the limit stays reached every later unsuspended dispatch under the sample is refused before dispatch with it; and that the runtime may hold the error while it stops its agents and then re-raise it, bare or as the first leaf of a group, for the runner to record as the sample's limit ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)). A sample message limit reached in a member's own conversation, outside a tool or handoff, reaches the runtime the same way; inside a tool or handoff, the ownership rule in [Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs) decides, and a later, shorter conversation is not refused. `TaskState`'s `token_limit` and `cost_limit` setters check only their own kind, ancestors first, stopping at the first node that raises; no swarm path sets them. The sample's time and working limits end the sample by cancellation and are outside these guarantees.
- A scorer that runs after the solvers sees `sample_limits()` as snapshots (`_LimitData`), not live nodes: no sample limit applies to its calls. A scorer called during solving, through `score(state)`, sees the live nodes.
- `as_solver()` (`inspect_ai/agent/_as_solver.py`) copies the agent's messages and non-empty output to the `TaskState` in a `finally`, so it survives errors and cancellation. The message copy is checked against the sample's message limit.
- A sample cost limit requires cost data for the task's model and role models, checked before the eval starts (`inspect_ai/model/_util.py`). Models a member resolves for itself are not checked.

## Design

### The node tree

The swarm opens its own nodes between the sample's and each member's:

```
sample limits (Inspect)       token · cost · turn · message · time · working
└─ swarm meter                meter, no limit: the swarm's total (ledger) and the
   │                          sample-limit watch
   ├─ swarm caps              cost node and/or token node: the stopping rule
   │  ├─ member lever         meter, no limit until stopped: the member's
   │  │  │                    meter (ledger) and the runtime's stop lever
   │  │  └─ member share      split shares (cost node / token node), when split != "pool"
   │  │     └─ member limits  the member's own limits, re-created per invocation
   │  │        └─ the member's work: generations, subagents, compaction, bridged calls
   │  └─ runtime lever        meter like a member's lever: model calls the runtime
   │                          and the controller make while members run
   └─ final meter             meter, no limit: the final step, outside the caps
```

A *meter* is two nodes with no limits, one in Inspect's token tree and one in its cost tree, which the ledger reads ([Swarm nodes](#swarm-nodes)). Everything below is inspect_swarm code in `src/inspect_swarm/_budget.py`, called from the runtime in `_swarm.py` and the member wrapper in `_member.py`.

### The budget parameter

`swarm(..., budget=Budget())` is the default. `Budget` (`src/inspect_swarm/_budget.py`) is a frozen pydantic model with seven fields: `cost`, `tokens` and `time` (the caps; `None` derives each from the sample's limit), `reserve` (the fraction of the sample's time limit a derived time cap holds back), `split`, `grace` and `derive`. [Budgets](../docs/budget.qmd) documents each field and its default; `tests/test_budget.py` covers validation and derivation.

`Budget` is a pydantic model, not a dataclass, because swarm-api.md requires every `swarm()` argument to reach the log faithfully: a pydantic model is logged as its fields, so two eval-set arms that differ only in their budget get different task identifiers, while a frozen dataclass is logged as its type name and they would be refused as "not distinct" ([swarm-api.md](swarm-api.md#logging-and-replay)). For the same reason the token cap is an `int` or a metering string, never a `TokenLimit` object, which inspect_ai logs as its class name. Replay hands `swarm()` the logged dict, which it validates with `Budget.model_validate()`, as it does for `Member`. Every field is a plain value, so a task can take each as a task parameter and sweep it with `-T`.

**Validation.** A field that cannot be a cap, reserve, grace or split is refused with `ValueError` naming the field when the `Budget` is built. Checks that need the roster or the sample run at swarm start: the weight count must equal the member count, and caps and shares must come out positive (below).

**Deriving caps.** At start the swarm reads `sample_limits()`. For each of cost, tokens and time where the field is `None` and the sample has a limit `L` with usage `u` so far:
- **cost and tokens:** the cap is what the sample has left, `L - u`; tokens are rounded down to a whole number and keep the sample node's metering `type`. A derived cost or token cap is entered as a cap node, so the ledger's `caps`, `split` and `swarm_budget()` read it as they read an explicit cap, but it tests nothing: it never raises and never begins a stop. The sample-limit watch stops the swarm when a check raises the sample's limit ([Sample limits are held](#sample-limits-are-held), The watch), and a second test that meters from zero would part from the sample's node by float rounding or a floored token formula and stop the swarm a call early.
- **time:** the cap is `L * (1 - reserve) - u`, in seconds from swarm start, enforced by the runtime's timer ([Stopping](#stopping), Triggers). The sample's time limit cancels the swarm where it is, which no runtime can hold, so the reserve is what gives the stop and the final step a chance to run before that deadline. Grace is not subtracted; instead every stop's grace is clipped when a sample time limit exists ([Stopping](#stopping)), so a short time limit does not fail at start for want of grace. A derived time cap of zero or less, when the time already used leaves nothing after the reserve, is refused (below).

A swarm that a scorer runs after the solvers is the exception: there the sample's limits are snapshots that no call is checked against ([How errors reach the runner](#how-errors-reach-the-runner)), so nothing can be watched. Its derived cost and token caps are still what the sample had left, and each tests itself and stops the swarm with `swarm_cap`, as an explicit cap does; a derived token cap there meters all tokens, since a snapshot carries no metering type. [Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) documents this for users.

**Refused at start.** A derived cost or token cap of zero or less means the sample's limit of that kind is already reached. When a model call would find that limit (the sample's node is live and its kind is not suspended), the swarm raises the sample's own limit error by running the check a pre-dispatch check runs, before it enters any node or starts any member; it writes no swarm record or ledger, and the `SampleLimitEvent` Inspect's check emits appears as usual; an enclosing swarm's holding site then holds it, and at top level the runner records the sample's limit. When both kinds are reached, a live one is raised even if the other is suspended. Where no reached limit is one a model call would find (suspended, or a scorer's snapshots), and for a derived time cap of zero or less, the swarm raises `ValueError` naming the limit and the usage already spent.

An explicit cap larger than the sample's remaining limit is allowed, with a warning; an explicit token cap is compared only with a sample token limit that meters the same tokens, so `Budget(tokens="output:2000")` under an all-token sample limit draws none. For time it says the sample's limit will end the swarm first, without a final step. For cost and tokens it says only that the sample's limit can stop the swarm first and that, once it is reached, further calls to the model provider are refused, the final step's included: which limit is reached first depends on prior spend and token formulas. No warning is logged where the sample's limit cannot end the swarm (its kind is suspended, or the limits are a scorer's snapshots).

Under `derive=False` nothing is derived: a cap left `None` is no cap, as it is under a sample without that limit, an explicit cap is checked and applied as above, and `reserve` has no effect. The sample's token, cost, turn and message limits stop the swarm as under the default budget, ([Sample limits are held](#sample-limits-are-held)); its time and working limits cancel it. A swarm cap stops the swarm even when its error is caught ([Stopping](#stopping)). A split with neither a cost nor a token cap is refused at start, as it is under a sample without those limits. A sample cost limit still needs cost data for every member's model (**Cost data** below), since Inspect refuses a call to an unpriced model under it.

This is what makes the cap one sample-level number: a task sets `cost_limit=B` once, and the single-agent arm, the epochs arm and the swarm arm all read it and can all spend to `B`, each ending on that limit when a check raises it. The other limit kinds a task can set do not derive caps:

- a sample **turn limit** already applies swarm-wide, because turns are recorded on every ancestor;
- a sample **message limit** applies to each member's conversation separately (leaf-only);
- a sample **working limit** is accepted but is unreliable under a swarm ([Each limit kind](#each-limit-kind)), so the swarm logs a warning at start when one is set.

**Cost data.** When a cost cap applies, or under `derive=False` a sample cost limit, the swarm checks at start that every member's configured model has cost data (`_get_model_info_direct(model).cost`), mirroring Inspect's own check for the task's models, and raises `PrerequisiteError` otherwise. A model a member resolves at run time (a subagent's model, for example) cannot be checked in advance. While a swarm cost cap, cost share or member cost limit is active, Inspect refuses its calls with `UnmeteredCallError`, which is not a limit error. Under meters and levers alone, whose limit is `None`, its calls are counted as unpriced ([The ledger](#the-ledger)).

### Swarm nodes

The swarm never uses Inspect's own node classes for its stopping rules; it subclasses them. `SwarmTokenNode(_TokenLimit)` is the token-tree node and `SwarmCostNode(_CostLimit)` the cost-tree node. For re-created member limits there are also `SwarmTurnNode(_TurnLimit)` and `SwarmMessageNode(_MessageLimit)`. Each overrides only the method that raises: `_check_self`, or `check` for the message node, which has no ancestors to check. A member time limit stays an Inspect `time_limit()`, created fresh per invocation: it raises where it was entered, in the member wrapper, not in the sandbox service.

**Cost is metered in the cost tree.** Every swarm node that limits or meters cost is a `SwarmCostNode`: the cost cap, each cost share, each re-created member cost limit, and the cost-tree node of each meter. Inspect records a call into the token and cost trees and then checks every tree in one pass ([Each limit kind](#each-limit-kind)), so a call that crosses a swarm cost node and a token limit raises one error holding both, and a reached cost node refuses every later call before dispatch. The error lists its limits by entry, the earliest first, so the sample's cost limit, entered before any swarm node, leads the error when one call reaches both it and a swarm cost node, and the runtime holds that error ([Sample limits are held](#sample-limits-are-held)). A `SwarmCostNode` also keeps the part of its cost recorded while token metering alone was suspended (`suspend_token_limit()`), for the ledger. A call made while cost metering is suspended (`suspend_cost_limit()`) adds to no swarm cost node: no cost cap, share or member cost limit counts it, and the ledger leaves its cost unattributed.

**Meters.** The swarm meter, each lever and the final meter are a `SwarmTokenNode` and a `SwarmCostNode` with no limits. The token-tree node meters tokens for the ledger and counts unpriced calls (`total_cost` is `None`); the cost-tree node meters cost. The token cap and token shares are single `SwarmTokenNode`s with a token limit. Unpriced calls add no cost and are counted separately (the ledger reports them). Under a swarm cost node with a limit, Inspect refuses them before dispatch; under meters and levers, whose limit is `None`, they run and are counted.

Swarm nodes differ from Inspect's in three more ways:

- **Ownership.** Each has an owner: the swarm, or one member. The runtime recognises its own errors by `source` identity against the nodes it created, split into *shared* nodes (swarm meter, caps, runtime lever, final meter) and *member-owned* nodes (that member's lever, shares and re-created limits). A combined error is the runtime's only when every limit it holds is: its first limit, the one its `source` reports, is one of these nodes, and so is each other limit, or is a nested swarm's node: a swarm node entered inside the member, or, for an error from the controller or the verifier, inside the swarm. Any other limit, such as one that agent code entered itself, makes the whole error foreign ([Stopping](#stopping), Member wrapper), except that an error holding one of the sample's own limits is held by the runtime whatever else it holds ([Sample limits are held](#sample-limits-are-held)).
- **Cap stop.** An explicit swarm cap, when exceeded, first calls the runtime's `stop("swarm_cap")`, for a native or a bridged member and for the controller (`_budget.py`, `SwarmNode.exceeded`), and only then raises. So the swarm stops even when the error never leaves the member: background work ends alone on it, and agent code can catch it ([Stopping](#stopping), Triggers). A derived cost or token cap tests nothing ([Deriving caps](#the-budget-parameter)), except in a swarm a scorer runs after the solvers, where it tests itself as an explicit cap does.
- **Messages.** When exceeded they raise `LimitExceededError` as usual, with the kind's `type`, except the lever, which raises `type="custom"`. The message names the swarm and the reason ("Swarm cost cap reached", "Stopped by the swarm: verified answer"). They write no `SampleLimitEvent`, which the viewer would show as a sample limit; the runtime's ledger records the stop instead, in its store entry and evidence event ([Ledger](#the-ledger)).

The swarm meter also watches the sample's cost and token limits, so that the stop begins on the check that raises one ([Sample limits are held](#sample-limits-are-held), The watch).

**Bridged members.** A node raises for a bridged member as for a native one: the bridge raises the limit in the bridged agent's own task ([Bridged generations](#bridged-generations)), so it reaches the member wrapper as a native member's does, and the nodes need not know which members are bridged. The bridge keeps every limit a bridged member's generations reach and raises them as one error, so a later limit is not lost behind an earlier one; [Interactions](#interactions), Bridged members, lists where the outcome still differs from a native member's. The swarm still records which members are bridged:

- `member(agent_or_factory, bridged=None)` takes an explicit `bridged: bool | None`, a field of the `Member` record.
- With `None` (the default), the member counts as bridged when its agent's or factory's registry name is in the `inspect_swe/` namespace (`registry_info(...).name`, read from the record before any agent is built; extension packages register as `package/name`, `inspect_ai/_util/registry.py`). That covers all of inspect_swe's agents, headless and interactive. Every other agent counts as native.
- The ledger records it, the metrics give a bridged member no tool-call run, since its CLI's tool calls leave no tool events, and `swarm()` refuses a bridged member beside a custom channel that has records ([swarm-communication.md Bridged members](swarm-communication.md#bridged-members)).

The wrapper sets a `current_member` ContextVar so the member's tools and `swarm_budget()` know which member they act for.

The lever is a meter. It never raises until the runtime stops the member, which closes a stop gate on both its nodes. The cost-tree node's gate raises on every check of the cost tree. The token-tree node's gate raises only while cost metering is suspended, when Inspect skips the cost tree, so one check raises the lever once. Inspect checks every tree that is not suspended before each dispatch and after each call, whatever the call's cost, so the member's next call is refused before dispatch and a call in flight raises when it returns, after it is recorded. This holds for a call made while token or cost metering alone is suspended. A call made with both suspended (`suspend_limits()`, as approval, review and in-process sentinel calls are) is not refused.

Its token-tree node's `ModelUsage` and its cost-tree node's cost are the member's meter for the ledger. The ledger reads the `ModelUsage` from `_TokenLimit._usage`.

The sample's own nodes are untouched: the swarm reads them, through the watch and by the identity of the nodes in an error, but never changes them. A sample limit reached inside a member, native or bridged, stops the swarm in order and then ends the sample, except in the accepted bridged cases ([Sample limits are held](#sample-limits-are-held)).

**Calls the runtime and the controller make.** M1's runtime makes no model calls, and a controller normally makes none. After M2 the runtime calls the task's verifier on each submission while members run ([swarm-scoring.md Verdicts](swarm-scoring.md#verdicts)). swarm-api.md and swarm-scoring.md leave the node that meters such calls to this design. They run under the *runtime lever*: a meter below the swarm caps, beside the members' levers.
- They count against the swarm's caps, as members' calls do, and the ledger reports them as the swarm's, not any member's.
- **Two contexts, so the levers stay siblings.** A task inherits the limit leaves of the context it is started from ([Limit trees](#limit-trees)), and swarm-api.md's controller starts members from inside its own `run` through the synchronous `start()`. If members were started from the controller's context, the runtime lever would be an ancestor of every member's lever, and a member's call would be charged to both. So the runtime sets the contexts up once per sample:

  ```python
  with swarm_meter, *caps:                        # token-tree and cost-tree nodes
      async with anyio.create_task_group() as members_tg:
          member_ctx = contextvars.copy_context()  # the caps, no runtime lever
          async with anyio.create_task_group() as runtime_tg:
              with runtime_lever:                  # entered once per sample (limits are single-use)
                  runtime_tg.start_soon(run_controller)    # in its own cancel scope
                  runtime_tg.start_soon(run_verifier)      # after M2: one submission at a time
      ...                                          # stop, grace and drain end both groups
  ```

  `start()` spawns each member from a copy of the saved context, `member_ctx.copy().run(members_tg.start_soon, _run_member, m)`. Both backends copy the current context when a task is spawned, so the member's lever is a child of the caps and never of the runtime lever, whenever the controller starts it: all at once, as `leaderless` does, or later, as a staged controller does. *Spike:* with this arrangement on asyncio and trio, two members started from the controller's task had the cap node as their lever's parent, and the verifier task's leaf was the runtime lever on each of two verifications.
- **Verification runs in the runtime's task, not the member's.** A member's wrapper hands its submission to the runtime's verifier task, which verifies submissions one at a time, as swarm-scoring.md requires, and queues the member's `MemberEnded` after the verdict. A verifier call made in the member's task would be charged to the member's lever.
- **Cancelling the controller cancels no member.** `run_controller` has its own cancel scope inside `runtime_tg`, and members live in `members_tg`, so step 0 of a stop cancels the controller and leaves the members to the soft stop and grace ([Stopping](#stopping)).
- The soft stop closes the runtime lever as it closes a member's, and the runtime ends its verifier task after grace. A verification that the lever or a reached cap refused, or that had not started, leaves its submission unverified, and finalisation verifies it inside the final meter (swarm-scoring.md's finalisation, step 1).
- Errors from `run` are classified leaf by leaf as in the member wrapper ([Stopping](#stopping)), after removing `start()` refusals raised because a stop had begun: swarm-cap leaves (whose node has already called `stop("swarm_cap")`) and runtime-lever leaves are the swarm's own and are removed, and only the remaining foreign leaves propagate ([Exhaustion and errors](#exhaustion-and-errors), Foreign errors).

### What each kind does in a swarm

| Kind | Swarm cap | Member limit | Split | Notes |
|---|---|---|---|---|
| cost | yes (`Budget.cost`, a cost node) | yes | yes | Recommended for comparisons, and required when members use different models. |
| token | yes (`Budget.tokens`, any metering type) | yes | yes | For single-model swarms or unpriced models. |
| time | yes (`Budget.time`, a runtime timer) | yes | no | A member time limit cancels the member, so its in-flight calls are unknown. From M2-5 it cancels the member's agent only; its background children then get the drain's grace ([swarm-background-members.md](swarm-background-members.md#budget-member-limits-and-the-ledger)). |
| turn | no | yes | no | A sample turn limit is swarm-wide. |
| message | no | yes | no | Per conversation. A node above members has no meaning. |
| working | no | rejected (`ValueError`) | no | Never enforced below the sample, and collapses under contention. |

- **Member limits** come from `member(agent_or_factory, limits=[...])`, a field of swarm-api.md's `Member` record, which logs each limit by kind and value (with the metering type, for tokens) and rebuilds it with the matching Inspect factory on replay ([swarm-api.md](swarm-api.md#members)). `member()` raises `ValueError` for a `working_limit`. The runtime reads each object's value (and metering type, for tokens) and creates fresh nodes from them on every invocation, which the member wrapper enters before it builds the member's conversation ([Stopping](#stopping), "Member wrapper and statuses"): a `SwarmCostNode` for cost; a `SwarmTokenNode`, `SwarmTurnNode` or `SwarmMessageNode` for tokens, turns and messages; and a new Inspect `time_limit(value)` for time. The time limit keeps its cancel-scope semantics.
- **The task's objects are never entered.** Limits are single-use ([Limit trees](#limit-trees)), so entering the task's objects would fail on a second member from `member(..., count=k)`, on the next sample, or on a second invocation. Re-creating them per invocation is what deepagent does for its subagents.

### Splits

`Budget.split` divides each capped kind among the k members:

- `"pool"` (default): no share nodes. Members draw on one budget, and a member may spend all of it. This is the team@k arm of swarm.md's first eval question.
- `"equal"`: every member has weight 1.
- A tuple of weights, one per member in roster order.

Allocation, with weights `w_i` summing to `W`:
- **Cost:** member i's share is `cap * w_i / W` dollars (a cost node).
- **Tokens:** shares are whole numbers that sum exactly to the cap. Each member first gets `floor(cap * w_i / W)`. The remaining tokens go one at a time to the members with the largest fractional parts, ties broken by roster order.
- **Zero shares:** a token share of zero (a cap smaller than the roster can split) is a `ValueError` at start, naming the cap and the member count. A cost share cannot be zero because weights and caps are positive.

A member that exhausts its share stops (its status is `share`), and its unused share is not given to others, so the split is a fixed experimental condition. A split with no capped kind is a `ValueError`. Shares nest under the swarm cap, so the cap still binds when shares add up to more than the cap because of overshoot; under a derived cap, which tests nothing, the sample's limit binds through the watch.

### Stopping

Every stop goes through one runtime method, `stop(reason)`. The first call wins: it records its reason and runs the procedure below, and later calls (a second member reaching the cap, the timer firing during grace) are no-ops. Reasons are a closed set: `all_done`, `submitted`, `verified`, `swarm_cap`, `swarm_time`, `sample_limit`, `quiescence` and `operator` ([swarm-operator-intervention.md](swarm-operator-intervention.md)). A controller may also return its own string, recorded as `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)).

swarm-api.md fixes the steps around the soft stop, so that nothing starts once a stop has begun:

0. **Close, synchronously.** Before its first await, `stop()` marks the swarm as stopping, so the controller's `start()` raises `RuntimeError` from then on (a refusal the runtime removes from `run`'s errors, so a controller that resumed and met it ends with the stop; [Exhaustion and errors](#exhaustion-and-errors), Foreign errors); from M2 it also closes the bus, which releases every member waiting in `swarm_wait` ([swarm-wait.md](swarm-wait.md#when-a-wait-ends-without-news)). For a stop the controller did not request (`swarm_cap`, `swarm_time`, `sample_limit`), it cancels the controller's `run`, which runs in a scope of its own and cancels no member.
1. **Soft stop.** For every member still running, close its lever's stop gate. A member, native or bridged, raises at its next pre-dispatch check (or after its in-flight call completes), including calls made while token or cost metering alone is suspended, so calls already in flight finish and are recorded, and no new generation or native compaction starts.
2. **Grace.** Wait until every member has returned, or the effective grace has passed. Effective grace is `Budget.grace`. When the sample has a time limit, it is clipped to half the sample's remaining time at the moment of the stop, so the final step has a chance to run in the other half; cancelled members' cleanup, which the hard stop waits for, can still use some of it.
3. **Hard stop.** Cancel the cancel scope of every member still running. Calls they have in flight are cancelled, and the ledger then reports the totals as incomplete ([The ledger](#the-ledger)).
4. **Finalise**, outside the caps ([The final step](#the-final-step)): with `first` in M1; in M2 with the controller's choice if it made one, else its `final` rule (`first` or `last`); after M2 with its choice or its final-answer chain.

Members that end during grace still get their statuses, evidence and `MemberEnded` events, but no controller acts on them. Members never started stay `pending`.

**Background work** (from M2-5). A member's `background()` work runs in an owner the swarm keeps for that member, inside the member's cancel scope ([swarm-background-members.md](swarm-background-members.md)). When the member's agent returns, the owner is drained by the same rule as a stop: the member's lever is closed with the reason `member_ended`, its children get up to the effective grace to finish the calls and tool calls they have in flight, and what is left is then cancelled and awaited. Only then does the member end ([The drain at member end](swarm-background-members.md#the-drain-at-member-end)). The procedure above reaches children through the owner unchanged ([At the swarm's stop](swarm-background-members.md#at-the-swarms-stop)): a draining member is running, so the soft stop finds its lever already closed, grace waits for its children, and the hard stop cancels them with the member's scope.

Why a soft stop:

- It keeps in-flight usage known: the soft-stop spike recorded every call, where cancelling would have left 3 of 9 unknown.
- It bounds overshoot the same way a reached cap does, by the calls holding a connection slot ([Overshoot](#overshoot-and-connection-slots)), plus native compactions already dispatched in their own pool.
- It needs nothing from inspect_ai beyond the limit setter.

Grace bounds members that are inside a long tool call (a test suite in the sandbox) when the stop arrives. A member stopped while a tool call is running ends at once if a nested model call meets the closed lever, since the lever's error leaves the tool call, and otherwise at its next generate. A member blocked in `swarm_wait` (M2, [swarm-wait.md](swarm-wait.md)) is released by step 0, so it does not spend the grace blocked in a tool. Grace does not bound a bridged member's cleanup after cancellation: the bridge kills its proxy in a shielded scope (`inspect_ai/agent/_bridge/sandbox/bridge.py`), which the hard stop waits for.

Triggers:

- **Explicit token and cost caps** trip themselves. A cap node calls `stop("swarm_cap")` when it is reached, for a native or a bridged member and for the controller, so the stop happens even when the cap's error never reaches the wrapper: a background task ends alone on it, and agent code can catch it and return normally. The node owns the stop: the wrapper records `swarm_cap` when it receives a cap error without foreign limits, while a member whose agent catches that error and returns normally remains `submitted`, and only the swarm's stop reason is `swarm_cap`. The other members would trip the reached cap at their next dispatch anyway, and the soft stop makes that uniform.
- **The sample's limits.** A held sample limit calls `stop("sample_limit")`, which sets the reason only if no stop has begun ([Sample limits are held](#sample-limits-are-held)). A derived cost or token cap starts no stop of its own, outside a swarm a scorer runs after the solvers: the stop at it begins when a check raises the sample's limit.
- **The time cap** is a timer task in the runtime's task group, not an Inspect `time_limit`. It calls `stop("swarm_time")`, so the time cap gets the same soft stop. The sample's own time limit stays a hard stop around everything.
- **Controller stops.** A controller requests a stop by returning from its `run` with a reason: `submitted`, `all_done`, `verified` or `quiescence` (the built-in `leaderless`: `submitted` at the first submission by default under a chain led by `first`, `verified` at the first passing submission by default under a chain led by `verify`, `quiescence` when every member has ended or is idle and at least one is idle, else `all_done` when every member has ended), or its own `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)).

**Member wrapper and statuses.** The wrapper does not call `run()`. `run()` builds the member's `AgentState` from its input before it enters its limits (`run()` in `inspect_ai/agent/_run.py`), so the input and preamble would be checked against the sample's message limit, not the member's; and it copies the input into a state of its own, so when an error escapes it the caller loses the agent's output (swarm-scoring.md's [Terms](swarm-scoring.md#terms)). So the wrapper enters the member's nodes itself, then builds the member's conversation on the `AgentState` the runtime keeps for the member, as `as_solver()` keeps one, opens the member's agent span and calls the agent on that state. Entered first, a member message limit replaces the sample's for that conversation from its first message, above or below it. Nothing catches the member's limit errors before the wrapper, so the wrapper classifies every leaf itself. It enters a limit scope of its own (Inspect's `limit_scope_marker()`) around the member, so that the limits entered inside it, by its agent or its background work, record it. The wrapper is `run_member()` in `src/inspect_swarm/_member.py`, and it splits an error that leaves the agent into its leaves with `classify_errors()` there; `tests/test_swarm_limits.py` and `tests/test_member.py` cover the statuses below. A normal return gives `submitted` or `unsubmitted` (below), and a hard stop `cancelled`.

The runtime's task for the member records the returned status, or `errored` when the wrapper raises, and queues the member's `MemberEnded`; the member's output is the output on the `AgentState` the runtime keeps for it, either way.

- A leaf that holds one of the sample's own token, cost, turn or message limits, whatever else it holds, is taken out first and held; with no foreign leaf beside it, the member ends `sample_limit:<type>` ([Sample limits are held](#sample-limits-are-held)).
- Of the other leaves, a leaf is the swarm's only when it is wholly the member's (`owns()` in `_background.py`): its `source` is one of the caps or the member's nodes, and each limit it combines (`LimitExceededError.limits`) is one of them, is a nested swarm's node (a swarm node entered inside the member), or is a stop of the member by itself (below), which a tool call's task group can combine with the member's limit as it is cancelled. Any other limit, such as a limit agent code entered itself or any other limit with no `source`, makes the whole leaf foreign, so it reaches that limit's owner. The status reads the leaf's own fields, those of its first limit.
- A group containing only the member's own limits (a member limit, its share, or its lever during a soft stop) gives the same status as the bare error would.
- A group with any foreign leaf re-raises only the foreign leaves.
- From M2, a `LimitExceededError` with `type="custom"` and no `source`, which an agent raises to stop itself, counts as the member's own too, bare or grouped, when every limit it holds is such a stop: the member ends `member_limit:custom` (M2-2 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m2-pull-requests); [swarm-lean-open-problems.md](swarm-lean-open-problems.md#2-m2-an-agent-raised-custom-limit-ends-only-the-member)). Until then it is foreign. Combined with the member's own limits, it leaves the status to them. The controller and the verifier never count it as theirs.
- Swarm cap leaves are removed from what propagates. They do not start the stop: the cap node began it when it was reached ([Stopping](#stopping), Triggers), before the error was raised. A cap leaf with no foreign leaves gives the member `swarm_cap`; with foreign leaves, only those propagate.

Member statuses are a closed set: `submitted`, `unsubmitted`, `stopped` (soft stop), `share`, `member_limit:<type>`, `swarm_cap`, `sample_limit:<type>`, `cancelled`, `errored`. Which of `sample_limit:<type>` and `stopped` a member gets when both apply is in [Sample limits are held](#sample-limits-are-held), Statuses. swarm-api.md's `MemberHandle.status` and swarm-scoring.md's record use this set unchanged. `unsubmitted` is a normal return whose `output.stop_reason` is `content_filter` or `model_length`, which is how `react()` returns after three refusals or an unhandled context overflow rather than a submit, and any normal return of a persistent member, which answers without returning ([swarm-persistent-members.md Endings](swarm-persistent-members.md#endings)); `submitted` is any other normal return of a member that is not persistent, and a persistent member stopped or ended while idle or at the boundary after an answer, which is the scoring deep dive's submission (M1-9 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m1-pull-requests); [swarm-lean-open-problems.md](swarm-lean-open-problems.md#6-m1-tighten-submitted-m2-document-stopping-on-the-first-proof)). Each member's status and stop cause go into its evidence and the ledger.

**The wrapper with background work** (M2-5; [swarm-background-members.md Entering the owner](swarm-background-members.md#entering-the-owner)). Inside the tool-state scope and the member's cancel scope, the wrapper enters the member's owner, and enters the member's nodes inside it, so the member's time limit cancels the agent and not its children. If building a factory-form member's agent started background work, the wrapper refuses it with a `RuntimeError` naming the member, which is foreign, so the member is `errored`. When the agent returns, its status is worked out as above and kept; the wrapper then drains the owner before the member ends. In the owner, a child whose error holds a sample limit hands it to the member's hold and ends alone ([Sample limits are held](#sample-limits-are-held)). A child that raises a bare limit error that is wholly the member's (the same test, over the member's nodes and the swarm's caps) ends alone, and its siblings and the member's agent continue. From M2-2, so does a child that raises a sourceless `custom` limit: it ends that child, not the member, as the same error from a synchronous subagent does; the rule above, `member_limit:custom`, applies only when the error leaves the member's own agent. Before M2-2 it is foreign there too. A foreign error from a child, during the agent's run or the drain, makes the member `errored`. A swarm cap reached by a child, inside a tool call or not, ends that child alone, so only the cap node, which starts the swarm's stop when it is reached, can stop the swarm on it ([Cap notification at the cap node](swarm-background-members.md#cap-notification-at-the-cap-node)).

### Exhaustion and errors

The runtime runs members in its own task group inside the swarm nodes. It handles what ends a member, the controller, the verifier or the final step as follows; `SwarmRun` in `src/inspect_swarm/_controller/_control.py`, `classify_errors()` in `_member.py` and `take_held()` in `_background.py` hold the mechanics, and `tests/test_swarm_limits.py` covers each case.

**Own nodes.** No error whose limits are all the swarm's leaves a member wrapper, bare or grouped. Shared caps become a `stop()`, called by the cap node when it is reached, and member-owned nodes become a status. So a cap whose error agent code caught still stops the swarm, even when the member or controller then returns normally.

**Foreign errors** (`TerminateSampleError`, a member's crash, a limit error with no sample limit in it that is not wholly the swarm's) propagate out of the wrapper, already stripped of the swarm's and the held leaves. An exception from the controller's `run` is classified leaf by leaf, bare or grouped ([swarm-api.md](swarm-api.md#controllers)): `start()` refusals raised because a stop had already begun are removed, so a controller that resumed just as the stop began ends with the stop and grace still runs; swarm-cap leaves and runtime-lever leaves are the swarm's own and are removed, so a controller's model call that reaches a cap ends through the stop already begun, whose reason is the first stop's (`sample_limit` when the watch, checked before a cap of its kind, saw the call reach the sample's limit too); held leaves are taken out ([Sample limits are held](#sample-limits-are-held)); the remaining leaves are foreign and propagate, an ordinary `RuntimeError` included, a single leaf bare and several as a group. The task group cancels the other members, so their in-flight calls become unknown, and the final step does not run. Ownership is decided once, where the error leaves the member, the controller or the verifier: each wrapper also removes its own and the held leaves from a group that holds a cancellation (the controller's, its stop's `start()`, `wake()` and callback refusals too), as trio raises when a cancellation arrives while errors are being raised, and raises the rest, the cancellation included. The runtime does not judge the task group's exception again: it re-raises it as it is, a single exception bare and several as a group, as `collect()` does. A combined limit error that holds a foreign limit and no sample limit propagates whole, so the runner records it by its first limit, which can be a member's limit or a cap: the sample then shows that limit and no error, while the member ended `errored`.

**Cancellation from outside** (the sample's time or working limit, an operator interrupt) arrives as a cancellation. The runtime does no awaiting work in that path.

**What the swarm raises.** After the record, the ledger and the metrics are written, the swarm raises, in order of precedence: the cancellation or foreign error that ended it, as it arrived; else the first error it held, unchanged, whose first limit is a sample limit, which the runner records as the sample's limit; else a failure to write the record, the ledger or the metrics. A failure to write the record, the ledger or the metrics that is not the error raised becomes a note on it, so a held limit carries each write failure as a note ([docs/scoring.qmd](../docs/scoring.qmd)). A held limit that a foreign error or a cancellation outranks is not a note: the ledger's `ended_by` names it. A foreign error outranks a held limit as Inspect ranks an error ahead of a limit where they meet ([limit-handling.md, Precedence](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#precedence)). Limits reached later in the stop are not in the raised error, and when the watch held first the raised error is the sample's limit alone, so other limits the same call reached are not in it either. Inspect's own limit nodes, such as a subagent's or a caller's, emitted their limit events when reached; the swarm's nodes emit none, and the ledger keeps what they did (the members' statuses, `caps` and `overshoot`). The output the final step or the provisional answer set stays on the `AgentState`, which `as_solver()` copies to the task state ([Not this design](#not-this-design) has the one exception).

**On every exit path** of a swarm that started, past the checks it makes at start, the runtime writes the record, the ledger and the output in a synchronous `finally`; a swarm refused at start writes none of them. Transcript events and store writes are synchronous (`transcript()._event()`, which `transcript().info()` also calls), so they run even during cancellation. The ledger records how the swarm ended:

- `stop_reason` keeps the reason of the swarm's own stop, the first `stop()`, so a sample limit reached during another stop leaves it unchanged. The one exception is an `operator` stop, which the ledger drops to `None` when the run fails or its record or metrics cannot be written, since an operator's stop can reach a run as it tears down (decision: Ransom, 2026-11-05; [Analysis: The ledger](../docs/analysis.qmd#the-ledger)).
- `ended_by` is `sample_limit:<type>` from the first error the swarm held, whatever followed it: a foreign error or a later cancellation does not replace it. With nothing held, it records what from outside ended the swarm, from direct evidence only: for a cancellation, the cause the sample shows (`sample_active().limit_exceeded_error`, a working limit or a limit a sandbox service routed to the sample; the sample's time node; or the active sample's interrupt action), as `sample_limit:<type>` or `operator`, else `unknown`; for a foreign error raised while the sample shows an outside cause, such as a member's cleanup that fails after the sample's time limit fired, `unknown`, since which came first cannot be read directly (Inspect records that case as a crash, not as the time limit). Otherwise `ended_by` is None. Attribution is limited to direct evidence on purpose: the runtime does not read exception contexts or compare deadlines to order a crash and a cancellation, and better attribution, if needed, belongs in Inspect.
- `interrupted` is set only when a foreign error or an outside cancellation ended the swarm. Held limits alone, including one that ended the final step, leave it false, so `total_complete` can hold for a run that ended on a sample limit. Whether the swarm stopped in order is read from `interrupted` and the members' statuses.

Member limits are not exhaustion. The wrapper records them as statuses, and the member's siblings continue.

The runtime keeps the swarm's own `AgentState.messages` to the task input plus the final assistant message. Member conversations live in their spans, the lanes of the swarm's timeline. A concatenation of members' conversations would be checked against the sample's message limit when `as_solver()` copies it ([How errors reach the runner](#how-errors-reach-the-runner)).

### Sample limits are held


A *sample limit* is one of the sample's own token, cost, turn and message nodes, the roots `sample_limits()` returns, recognised by identity. A limit error is held when any of its limits is a sample limit, whatever else it holds: the swarm's caps, shares, levers and member limits, a nested swarm's nodes, a limit agent code entered (a member's `run(child, limits=[...])`, a deepagent subagent's), or a limit entered outside the swarm (a caller's `run(swarm(...), limits=[...])` limit, an outer swarm's cap). Holding adds the orderly stop and changes nothing about who owns the error: Inspect's ownership rules ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)) decide, inside the swarm, whether a member's tool, handoff or `run()` takes a limit error before a holding site sees it, and, once the swarm raises it again, whether a tool, handoff or `run()` enclosing the swarm takes it. A message limit is one a tool or handoff can own, so a sample message-limit error can become a tool error on either side; one the ownership rules leave unowned reaches a holding site, or the runner, as any other.

**Where.** Every site that decides ownership holds: the member wrapper, the member's background owner, the controller, the verifier, the result contract's `answer_key` (a key that reaches a sample limit leaves the answer with no key), and a catch around the whole final step. Each takes held leaves out of a group as it takes its own leaves out, including the group trio raises when a cancellation arrives while errors are raised. Holding keeps the error as raised, with every limit in it. A group that holds only limit errors and is not an `ExceptionGroup`, which only task code builds by subclassing `BaseExceptionGroup`, is refused with a `TypeError` at the member, the controller and the verifier, after its limits are held (decision: Ransom, 2026-12-11).

**What holding does**, synchronously: the runtime keeps the error if it is the first held, and calls `stop("sample_limit")`, which, as every `stop()`, does nothing once a stop has begun; the site then ends as it ends on its own limit: a member ends `sample_limit:<type>` after draining its background work, a background task ends alone, the controller's `run` ends, a verification leaves its submission unverified, and the final step ends. A held error never calls the member's fatal callback and never fails the swarm. The watch holds a sample cost or token limit the same way, on the check that reaches it, so an error held twice is harmless.

**The watch (cost and tokens).** The swarm meter's token node watches the sample's token limit, and its cost node the sample's cost limit, under every budget. Each is checked whenever the sample's node of its kind is, on a model call's check before dispatch or after the call, after that node and with the same comparison. On a check that finds the sample's limit reached, the meter node gives the runtime the sample's limit error to hold and so begins the `sample_limit` stop, in the same synchronous step; it raises nothing itself, since the sample's node raises on that check. So on every check on which the sample's cost or token node raises, whatever the budget, the stop begins and the limit is held, even when the error then reaches no holding site: agent code that catches and drops it, or a bridged CLI cancelled before it delivers it. The swarm meter is entered before the caps, so it is checked before the caps of its own kind. A swarm a scorer runs after the solvers installs no watch, since the sample's limits there are snapshots. A `TaskState` setter's per-kind check does not reach the watch.

**Turn and message limits** have no meter node and are not watched: they are held where their error first reaches a holding site. After a turn limit is reached, that is the next call any member, the controller or the verifier makes, since each is refused with it. A message limit is measured on each calling conversation, so a later, shorter conversation is not refused.

**Exact spend.** As Inspect's own checks do, the check before dispatch counts usage exactly at a token, cost or turn limit as reached and the check after a call does not. A call that spends exactly the limit raises nothing; the next call to the provider, by any member, the controller, the verifier or the final step, is refused, and that refusal is held. If no later check raises the limit, the swarm ends normally with nothing held, and Inspect's exit check, which records only an exceeded limit, records nothing.

**What the stop adds.** For a reached token, cost or turn limit, which already refuses every member's next call, the soft stop adds little, but its other steps still matter: a member in a long tool call gets grace instead of being cancelled at once, a member in `swarm_wait` is released, and no member starts.

**Which reason.** The first `stop()` sets `stop_reason`, so when an explicit cap and a sample limit are reached together the reason is whichever stop comes first. The watch is checked before the caps of its kind, so a call that reaches an explicit cap and the sample's limit of the same kind stops with `sample_limit`; an explicit cap whose stop comes first keeps `swarm_cap`, such as a token cap reached on the same call as the sample's cost limit (Inspect checks every token node before any cost node), or a cap reached before an unwatched turn or message limit's error reaches a holding site. In every order the sample's limit is still held, the members still stop in order, and it is still raised.

**Statuses.** A member that a held error ends is `sample_limit:<type>`, the type of the error's first limit; with a foreign leaf beside the held one, only the foreign leaves propagate and the member is `errored`. Once a sample token, cost or turn limit is reached, a call whose check raises it raises it ahead of the member's closed lever, so the members that stop on such a call end `sample_limit:<type>` rather than `stopped`. A call the model cache answers at exactly the limit is not refused before it is served and its check after the call does not raise the limit, so it can meet only the closed lever and end `stopped`. A member whose agent returns without another call keeps the status its return gives. A background child whose error holds a sample limit hands it to the member's hold and ends alone ([swarm-background-members.md The owner](swarm-background-members.md#the-owner-m2-5-inspect_swarm), How a task ends).

**Dropped errors.** A sample cost or token limit is held by the watch on the check that raises it, so agent code that catches and drops its error changes nothing. A turn, message or setter-checked limit whose error is dropped is not held: after a turn limit the next call anyone makes is refused and that refusal is held; if no call follows, the swarm ends normally and Inspect's exit check records the limit only if it is exceeded. A message limit is measured per conversation and the exit check does not cover it, so a dropped message-limit error is held only if a later conversation reaches the limit too. With nothing held, `ended_by` is empty, since the swarm saw no evidence.

**What the swarm raises and records** for a held limit is in [Exhaustion and errors](#exhaustion-and-errors): the first held error, raised after the record, the ledger and the metrics are written unless a foreign error or an outside cancellation outranks it, and the ledger's `ended_by`. The final step under a held limit is [The final step](#the-final-step).

**Bridged members.** A sample limit reached inside a bridged generation is held as a native member's is, and the ledger records it. A cost or token limit is held by the watch on the call's check that reaches it, so the swarm begins its stop at once, even while the CLI, which has received its limit reply, keeps running. The bridge keeps every limit it is given, so a sample limit is not lost behind a swarm limit: a filter's parallel calls that reach both, and a host tool's model call that reaches the sample limit after the bridge kept a member limit, raise one error that holds the sample limit, which the member wrapper holds when the CLI exits. A bridged agent cancelled before its CLI exits (a swarm hard stop after grace, a controller hard stop, the member's time limit, or bridged background work cancelled at the end of the member's drain) loses nothing for a cost or token limit, which the watch already holds. For a turn or message limit the bridged member's error arrives only when its CLI exits, so a swarm whose only running members are bridged CLIs that keep running after such a limit reply begins its stop when the first of them exits. One rare case is accepted with no swarm workaround (decision: Ransom, 2026-11-04): if the bridged agent is cancelled before its CLI exits, the cancellation is delivered first and the swarm loses the turn or message limit. After a swarm or controller hard stop, the member ends `cancelled`; a member time limit records `member_limit:time`; if only bridged background work is cancelled during the drain, the member keeps its foreground status and `background_cancelled` increases. `ended_by` is then empty; Inspect records a lost turn limit that was exceeded when the solvers return, and a lost message limit is not recorded.

**Nested swarms.** A swarm running in another's member holds a sample limit, stops in order and raises it, including when the error also holds the outer swarm's cap or one of its levers; the error the outer member's wrapper then receives holds the sample limit, so the outer swarm holds it too and stops in order, and for a cost or token limit the outer swarm's watch, which wraps the inner swarm's calls, has already begun its stop. One that derives a cost or token cap and starts after the sample's limit of that kind is reached raises it at start ([The budget parameter](#the-budget-parameter), Refused at start), and the enclosing site holds it; one under `derive=False`, or with an explicit cap of that kind, starts, and the first call the reached limit refuses is held. Holding does not shield an inner swarm from its enclosing swarm's cancellation: the outer hard stop cancels a swarm running in an outer member still running after grace, which then ends as on any outside cancellation, its grace and final step cut short and its ledger `interrupted`.

### The final step

After the members have stopped, the runtime leaves the cap nodes and runs the final step ([Final answer](swarm.md#controller-topology-termination-final-answer)) inside the final meter, whenever no foreign error and no outside cancellation ended the swarm, whether or not a sample limit is held. The swarm's own caps no longer apply to it. The sample's limits do, and so does every limit that encloses the swarm: a caller's `run()` limits, and for a nested swarm the outer swarm's caps and its member's lever and limits. An enclosing limit reached alone is foreign and propagates ([Exhaustion and errors](#exhaustion-and-errors)). M1's final answer is `first`, which picks among existing submissions and makes no model call ([swarm-scoring.md](swarm-scoring.md#the-final-answer)); after M2 the final step can also verify submissions not yet verified (including those from members that ended during grace) and call `synthesize` ([swarm-scoring.md The provisional answer and finalisation](swarm-scoring.md#the-provisional-answer-and-finalisation), [`synthesize`](swarm-scoring.md#synthesize)). `vote` and `reporter` make no calls.

- **Under a reached sample limit.** A model call the final step makes under a reached sample token, cost or turn limit is refused before dispatch and costs nothing. The final step's catch holds the refusal, the final step ends, and the record keeps the provisional answer with `provisional: true`; a chain that reaches `synthesize` with submissions and no synthesis result keeps the answer the chain gives without it, empty with the reason `not_synthesized` when no other mode of the chain supplies an answer or another reason ([swarm-scoring.md The provisional answer and finalisation](swarm-scoring.md#the-provisional-answer-and-finalisation)). A call the model cache answers is not dispatched and adds no usage, but it still counts a turn and is checked after it returns, so it completes only when the other checks permit it ([Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits)). A final step that makes no model call, such as `first`, `last` and `vote`, a verifier that runs a test suite in the sandbox, or an artifact task's final verdict that calls no model, completes and its answer is final, unless the sample's message limit refuses a conversation it builds. That can happen at any point of finalisation: while a verifier builds its own state, or at the final conversation `finalise()` sets after the final answer, a synthesized one included, has been chosen and set as the output. The refusal is held like any other, and the record keeps whatever answer was the output when it came, with `provisional: true`, which says that finalisation did not complete, not which answer is present: the provisional answer when the refusal came before `finalise()`, the final answer when it came at the final conversation. Approval, review and in-process sentinel calls inside it are not refused ([Interactions](#interactions), Approvals and monitors).
- **A model-calling final step after a budget ending.** A task that needs one sets an explicit cap below what the sample has left, such as `Budget(cost=0.9 * R)` when `R` is left of the sample's cost limit at swarm start. The margin is best effort: the calls in flight when the cap stops the swarm spend from it first, and one large call can cross both the cap and the sample's limit. A reached cap admits only calls that already hold a connection slot, plus native compactions already dispatched in their own pool ([Overshoot](#overshoot-and-connection-slots)), so the overshoot depends on the models' configured maximum connections and call size, not on the member count. Fan-out inside a member (a synchronous deepagent's parallel subagent calls) is covered, since those calls also hold slots; approval, review and in-process sentinel calls are not, since no swarm node meters them. The bound is loose for the budgets users can afford. Whatever the margin, the final step's calls that find the sample's limit reached are refused and held as above.
- **Time.** The sample's time limit cancels the swarm where it is. The derived time cap holds back `reserve` (default 5%) of the sample's time limit so that the swarm stops on `swarm_time` and the final step has a chance to run before that deadline, and grace is clipped to half the sample's remaining time so that the final step has a chance to run in the other half ([Stopping](#stopping)); cleanup the hard stop waits for, such as a bridged member's shielded proxy shutdown, can still take some of it. `reserve` applies to the time cap alone; keeping the field, with its default and validation, keeps every logged `Budget` valid on replay and every task identifier unchanged.
- **Provisional answer.** The runtime keeps a provisional answer current as members submit, from the submissions and verdicts available so far: `first` in M1, and after M2 the chain without `synthesize` ([swarm-scoring.md](swarm-scoring.md#the-final-answer)). A foreign error or an outside cancellation that skips the final step leaves it as the sample's output, with the record's `provisional: true`. A final step that a held limit ends leaves the answer that was the output when the limit came (above).
  - **In M1 it is stable.** `first` is the earliest submission, and no later one can displace it, so an ending that skips the final step costs the orderly stop, not the answer.
  - **After M2 it can differ from the final answer.** Finalisation verifies submissions whose verification was refused or not yet run (a member that submitted late, or during grace), then reapplies the chain, so a submission that was unverified provisionally can pass and be chosen. A sample limit that refuses the final step's verifier calls leaves the provisional answer, which may not be the one finalisation would have chosen. `synthesize` likewise has no provisional equivalent.

### The ledger

The ledger is what analysis compares across arms (swarm.md: "caps are stopping rules; comparisons use realized cost"). It is written once, in the runtime's `finally`, as an evidence event of kind `ledger` ([swarm-event-types.md](swarm-event-types.md#how-inspect_swarm-writes-them) defines its format) and as a `StoreModel` under `inspect_swarm:ledger`, so scorers and the analysis helpers read the same record.

```python
class Meter(BaseModel):
    usage: ModelUsage          # token-tree node: every non-suspended recorded call
    cost: float                # cost-tree node: priced calls, token-suspended ones included
    suspended_cost: float      # cost recorded while token metering was suspended

class Calls(BaseModel):        # counted from ModelEvents
    calls: int                 # completed, non-cache model calls
    cache_replays: int         # events with cache="read": charged zero
    errored: int               # attempts that ended in an error, cancellation included, and retries inside a call: usage unknown
    no_usage: int              # completed with output but no usage
    unpriced: int              # completed with usage whose total_cost is None

class MemberLedger(BaseModel):
    name: str
    status: str                # closed set, see Stopping
    bridged: bool              # declared, or an inspect_swe agent
    meter: Meter               # the member's lever
    calls: Calls               # events in the member's spans
    cancelled: bool            # the member's scope was cancelled (hard stop, time limit)
    background_started: int    # from M2-5: tasks background() started in the member's owner
    background_cancelled: int  # of those, ended by a cancellation: the drain's end, a foreign error or the hard stop

class SwarmLedger(BaseModel):
    version: Literal[1] = 1
    budget: Budget             # as configured
    caps: dict[str, float | None]           # derived or explicit, per kind
    sample_limits: dict[str, float | None]  # at swarm start
    members: list[MemberLedger]
    runtime: Meter             # the runtime lever: controller and in-run verifier calls
    final: Meter               # the final meter
    swarm: Meter               # the swarm meter: members, runtime, final step, anything else in its context
    calls: Calls               # every event in the swarm's span tree: members, runtime, final step
    unpriced_calls_recorded: int  # per-call count from the swarm meter's token-tree record()
    sample_delta: ModelUsage   # the sample's model usage over the swarm's lifetime
    unattributed: ModelUsage   # tokens: sample_delta minus swarm.usage; cost: sample_delta's cost minus swarm.cost
    unpriced_models: list[str] # models in sample_delta with tokens but no cost
    native_compaction_classes: list[str]  # ModelAPI classes that override compact(), of the models the swarm generated with
    overshoot: dict[str, float]  # per capped kind: usage at the end minus the cap, if positive
    stop_reason: str | None    # the swarm's first stop, closed set, see Stopping (sample_limit when a sample limit began it); None when no stop began
    ended_by: str | None       # sample_limit:<type> from the first limit held, or the sample limit or operator that cancelled the swarm; unknown when an outside cause may have but cannot be attributed; see Exhaustion; else None
    interrupted: bool          # a foreign error or outside cancellation ended the swarm
    final_cancelled: bool      # the final step was cancelled
    resumed: bool              # the sample resumed from a checkpoint (see Compatibility)
    total_complete: bool
    attribution_complete: bool
```

Sources and coverage:

- **Per-member usage comes from the member's lever**, not from summing model events. The lever's token-tree node records every call made in the member's context:
  - the member's own generations;
  - its synchronous subagents and any tool that calls a model;
  - summary and native compaction (when the provider reports usage);
  - bridged generations;
  - background children, since they inherit the member's context ([swarm-background-members.md Budget, member limits and the ledger](swarm-background-members.md#budget-member-limits-and-the-ledger)).

  Its cost-tree node meters the cost of the same calls, including those made while token metering alone is suspended. Neither node records a call made while its own tree is suspended: the cost-tree node misses the cost of calls made under `suspend_cost_limit()`, and both miss approval, review and in-process sentinel calls, which run with cost, token, turn and working limits suspended. The lever excludes cache replays (they record nothing) and calls with no usage (nothing to record). The ledger reads tokens and cost from their respective meter nodes, including native compaction when usage is reported.
- **Call counts come from events across the whole interval.** The ledger scans every `ModelEvent` whose span ancestry includes the swarm's agent span: member spans, the final step, the runtime meter's calls, and any other call in the swarm's span. Per-member counts use the member's spans.
  - **Pricing is per call.** `record_and_check_model_usage()` sets the cost on the same `ModelUsage` object the call's event holds (`_model.py:3064-3066`), so every completed non-cache event shows whether that call was priced. *Spike:* the live event and the logged event both read \$0.05 for a priced call. This covers calls no token node sees: approval and review calls, and generations on any auxiliary path. It also covers a router or fallback that prices one serving model and not another, which aggregates cannot show because `ModelUsage.__add__` keeps the known cost.
  - The token-tree node's own per-call count (`unpriced_calls_recorded`, taken in `record()` before aggregation) and `unpriced_models` (models whose sample delta has tokens but no cost) are kept as cross-checks.
  - **Errored and usage-less calls:**
    - `errored` counts every non-cache attempt whose event ended with an `error`. That includes Inspect's cancellation (`_model.py:1666-1674`), attempt and stream-idle timeouts (`_model.py:1641-1650`), transport and SDK timeouts, errors after streaming began (`src/inspect_ai/model/_openai.py:1562-1569` handles an SDK error after HTTP 200), and provider error responses, whether or not a retry later succeeded (`_model.py:1652-1657`).
    - It also counts the requests a provider's client retried inside one call, which Inspect's HTTP hooks add to the event's `retries` (`log/_samples.py:781-786`). Each retry follows a failed request, and the event keeps the usage of only the last one.
    - None of these records usage, and the event keeps only an error string, not a status code (`event/_model.py:126`). So the ledger cannot tell a request the provider rejected before inference from one it ran and billed, and counts every errored attempt as unknown expenditure. There is no zero-spend exception, not even for rate-limit (HTTP 429) rejections.
    - A refusal at Inspect's own pre-dispatch check is not counted: it is raised before the event exists (`_model.py:1568-1570`) and sends nothing.
    - `no_usage` counts events completed with output but no usage (`_model.py:1733-1736`).
    - Retries are common, so many real runs will report lower bounds. The counts say by how many attempts; [Not this design](#not-this-design) lists the inspect_ai change that would let verified rejections count as zero.
  - **Cache replays** (`cache="read"`, `src/inspect_ai/event/_model.py:135`) are counted and excluded from the pricing and usage checks.
- **Native compaction is judged by capability.** From inspect-ai 0.3.296 (inspect_ai#6939), `Model.compact()` records a model event for each attempt, completed with its usage, error or cancellation, and the ledger counts those events as calls, as it does generations. The capability check below predates those events and stays: it is conservative, and whether the events can replace it is [open question 2](#open-questions). The driver's `CompactionEvent` is written only after a compaction succeeds, and the strategy class name it records proves nothing about what the strategy called, so strategy names cannot replace it either.
  - The ledger therefore decides by capability, over the models the swarm's generations used. Every native compaction needs an instance of a `ModelAPI` subclass that overrides `compact()`, today OpenAI's and Anthropic's (`src/inspect_ai/model/_providers/openai.py`, `anthropic.py`).
  - When the swarm starts, the ledger opens Inspect's `collect_model_events()` in the swarm's context, so it collects each completed generation started there, by members, the runtime and the final step, with the `Model` that made it, whatever sink its event went to. It lists in `native_compaction_classes` the class of each such model's `api` whose `compact` is not `ModelAPI.compact`, built-in or custom. It takes the classes from the collected generations at each transcript event and at the end, then drops the generations, so it does not keep their events alive after a bounded transcript evicts them.
  - If the list is empty, no model the swarm generated with can compact natively. If it is not, completeness cannot be established, whether or not any compaction happened, and the total is a lower bound.
  - A class that is only loaded does not count. Importing a provider loads its class, and inspect-ai imports the Anthropic provider on every generation when the `anthropic` package is installed, whatever the model, so a process-wide test would clear `total_complete` for every swarm on such a machine.
  - The one case outside this test is a native compaction on a model the swarm never generated with: code that calls `Model.compact()` on another model, or on a model whose only generations ran in a task that does not inherit the swarm's context. That is the claim's stated limit, as the filesystem observation limit is for communication ([Security](swarm.md#security)). A call still in flight at the end is not collected, but it counts as errored, which already clears `total_complete`.
- **The sample delta** is the sample's model usage at the end minus at the start. `unattributed` is what it holds beyond the swarm meter: the tokens and cost of approval, review and in-process sentinel calls, the cost of calls made while cost metering alone was suspended, plus anything that ran in the sample during the swarm outside its contexts.
- **Totals per arm** stay as swarm.md set them: Inspect's sample `model_usage`, which every arm has. It includes the task's scorer calls, because it is read after scoring; M1 accepts that, since every arm is graded by the same scorers (decision: Ransom, 2026-10-08). The ledger is written when the swarm returns, before scoring, so its own figures (the meters and `sample_delta`) cover the solve only. When swarm-scoring.md's deferred cost boundary is built, arm totals move to its `solve_usage` ([swarm-scoring.md](swarm-scoring.md#the-cost-boundary-deferred)). The ledger reconciles with the sample's usage over its own interval: `unattributed` must not be negative in tokens or, beyond a tolerance of `1e-9` of the cumulative end cost of the models used in the interval, in cost. The tolerance is relative to the cumulative cost, not the delta's, because the delta is a difference of cumulative sums and carries their rounding error; it also absorbs summation order, since the sample sums per model and the meters sum per call. A negative remainder would mean the swarm counted a call twice, so the implementation logs an error and tests pin it.

Claims. Completeness is judged over the whole interval the ledger covers (members, the runtime lever, the final step and any other call in the swarm's span), and is conservative where calls cannot be observed:

- `total_complete` requires all of:
  - no agent loop was cancelled: no member `cancelled`, no `interrupted`, no `final_cancelled`, and from M2-5 `background_cancelled == 0` for every member. A cancelled loop may have had a native compaction in flight that left no trace.
  - in the swarm-wide `calls`: zero `errored`, zero `no_usage` and zero `unpriced`;
  - zero `unpriced_calls_recorded`, and `unpriced_models` empty;
  - `native_compaction_classes` empty.

  Otherwise the arm's total is a lower bound, reported with the counts that cleared the flag. M1's `SwarmColumns` for `samples_df()` carry `errored`, `no_usage`, `unpriced` and the unpriced models; the other reasons (cancelled members, `interrupted`, `final_cancelled`, `unpriced_calls_recorded`, native compaction classes) stay in the ledger (decision: Ransom, 2026-10-20). These calls are missing from the sample's `model_usage` too, so the flag applies to the arm's total, not only to the swarm's figures. It judges the solve only: the task's scorer calls, which the sample total also includes, run after the ledger is written and are judged by nothing, as in any Inspect eval.
- **The compaction rule is strict for the models the swarm uses.** Any run whose swarm generated with an OpenAI or Anthropic model, or a custom provider with native compaction, reports a lower-bound total, whichever compaction strategy its members chose. Choosing `CompactionSummary` does not change that, because nothing observable proves no code called `Model.compact()` on that model. Complete totals are possible today only when the swarm generates with no native-compaction provider.
  - inspect_ai#6939 (0.3.296) emits an event from `Model.compact()` at invocation, completed with its usage, error or cancellation. Judging native compactions per call from those events, like generations, instead of by capability is [open question 2](#open-questions).
- `attribution_complete`: `total_complete`, and `unattributed` has zero tokens and its cost is within the tolerance of zero. Otherwise per-member figures are lower bounds, and the arm's total is unaffected. Approval, review and in-process sentinel model calls always leave their tokens and cost unattributed, so runs that use them report per-member figures as lower bounds.

### Budget splits as a sweep axis

Agent count, budget and split are task parameters. The task sets the sample limit once, and the swarm derives its cap from it, so every arm can spend to the same limit, and a swarm arm's budget ending, when a check raises the sample's limit, is that limit, raised as a single agent's is; [Budgets: Sweeps](https://meridianlabs-ai.github.io/inspect_swarm/budget.html#sweeps) has the example task.

swarm-api.md's version of this task passes the cap explicitly, `Budget(cost=cost)`, with no sample limit; both work. Deriving it from `cost_limit` is what lets a single-agent arm and an epochs arm read the same number. Because `Budget` is a pydantic model, arms that differ only in `split` are distinct in an eval set ([The budget parameter](#the-budget-parameter)).

- **Matched cap (swarm.md's first question).** Sweep `k` at a fixed `budget`, with `split="pool"`. A run with `k=1` is the single-agent arm with the same accounting.
- **Ord's grid (agent count × per-agent budget b).** Sweep `k` and `b` with `budget = k * b` and `split="equal"`; each member's share is `b` when nothing ran before the swarm, as in the example task. A derived cap is what the sample has left at swarm start, so after a setup solver that spent part of the limit each share is that remainder over `k`; label such a grid by the cap the ledger's `caps` records.
- **Split as an ablation.** Hold `k` and `budget` fixed and sweep `split`. Pool and equal differ in whether one member can starve the others, which is a coordination effect worth measuring.

In every arm, analysis uses realized cost from the ledger and the sample, not the cap; the cap is recorded only as the condition.

### Interactions

**deepagent subagents.**
- Synchronous subagents run inside deepagent's `agent` tool, in the member's context, so the member's lever, share and limits meter them. A subagent's own `Subagent.limits` nest below, and its own limit errors come back to the member as a "Subagent stopped" result (`src/inspect_ai/agent/_deepagent/agent_tool.py:551-569`).
- A swarm cap, share, lever or member token, cost or turn limit reached inside a subagent leaves deepagent's `agent` tool and reaches the member wrapper at once; a member message limit becomes a `limit` tool error, as before ([Limit errors inside tools](#limit-errors-inside-tools-and-handoffs)).
- Parallel-safe subagent calls run concurrently, so one deepagent member can hold several connection slots. The overshoot bound counts slots, not members, so it covers this.
- Background subagents stay rejected in M1 (swarm.md). M2 supports them through a private inspect_ai seam for where `background()` starts work and an owner per member in inspect_swarm (AI-5 and M2-5 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m2-pull-requests); [swarm-background-members.md](swarm-background-members.md)). Children already inherit the member's context, so the lever stops them at their next call, and the drain awaits them through that owner. A child stopped by one of the member's nodes (its lever, share or limits) or by a swarm cap ends alone; its siblings and the member's agent continue, and the agent meets a reached shared node at its own next check.

**Bridged members.**
- Bridged generations are metered by the member's nodes, and a node reached in one stops the member as it stops a native one ([Swarm nodes](#swarm-nodes)): swarm caps, shares, member limits and soft stops give the same statuses, and a call in flight at a soft stop completes and is recorded.
- A member that uses the bridge may also start background work, which its owner drains and stops as for any member ([Stopping](#stopping), Background work).
- A sample limit reached inside a bridged generation is held as [Sample limits are held](#sample-limits-are-held), Bridged members, says.
- A CLI retry, or another request already in flight, can change a bridged member's ending. The member reaches its own limit and the bridge keeps that error. If a swarm limit entered before the member's limits (the token or cost cap, a share, or the lever a stop closes) has also been reached when the CLI retries, or when a call already in flight finishes, the bridge adds it to the kept limits, and it leads them. The member then ends `swarm_cap`, `share` or `stopped` rather than `member_limit:<type>`, whichever tree each limit is in. Cap promotion starts the swarm's stop when the cap is reached. Share promotion ends only that member; other members can continue. A native member ends on its own limit at once, so this applies to bridged members only. In every case the bridge refuses later requests and new host-tool calls at entry once it keeps an error ([Bridged generations](#bridged-generations)). Requests and host tools admitted before it go on, and each of their model calls, generations and native compactions included, is refused only by a reached token, cost or turn limit on its own path; a kept message limit does not refuse them. Calls already dispatched finish and are charged. Approval, review and in-process sentinel calls, which Inspect makes with cost, token, turn and working limits suspended, skip this guard: one pending in a request already in flight still calls its model after the bridge keeps a limit. Cost, token, turn and working limits neither charge nor refuse these calls. Message and time limits remain active.
- A limit entered before the swarm, such as a caller's token limit (`run(..., limits=[token_limit(...)])`), that a bridged member's later call reaches after its member limit leads the kept limits too: with no sample limit among them the error is foreign to the swarm, the member ends `errored`, and the caller's `run()` returns its limit. In a swarm nested inside a member of an outer swarm, the outer member's limit, share or cap reached that way leads the inner member's error; the inner swarm re-raises it, and the outer member, which owns every limit in it, ends with its own status.
- A vendor swarm as one member (Codex multi-agent, Claude Code teams) is metered as one member: all its internal agents' generations go through its bridge. Its member limits are the vendor swarm's budget.
- A user-supplied bridged host tool that calls a model and reaches a swarm limit answers the CLI with a `limit` tool error. If the host call does not own the limit (`owned_by_call()`), the bridge also keeps it, as for a generation ([Bridged generations](#bridged-generations)): the CLI's later requests are refused, and the member ends on it once the CLI exits. Message limits stay the call's own, so a tool's longer conversation can fail while a shorter CLI request still succeeds. The swarm's own tools make no model calls.

**Bus channels (M2) and messages (later).** swarm-communication.md leaves to this design how limits treat its channels.
- Its storm controls (payload size, rate, inbox cap) are bus rules, not Inspect limits. They never raise `LimitExceededError` and never touch a swarm node.
- The swarm's communication tools make no model calls, so no swarm node is checked inside them, and a message costs its sender and its reader only the generations around the tool calls.
- **Waiting in `swarm_wait`** (M2, [swarm-wait.md](swarm-wait.md#time)) is wall-clock time inside a tool call. It counts towards the member's time limit, the swarm's time cap and the sample's time limit, as any tool call does. Inspect reports waiting time only for connection slots, model retries and pauses (`src/inspect_ai/_util/working.py:41-48`, its callers in `util/_concurrency.py:300` and `model/_model.py`), not for a tool blocked on an event, so the wait also counts as working time at a sample `working_limit`. This design keeps it so: a wait reported as sample waiting time would collapse with the other members' waits, as connection waits do ([Each limit kind](#each-limit-kind)), and member working limits are rejected anyway. The idle-time metric measures these waits separately ([swarm-wait.md Metrics](swarm-wait.md#metrics)).
- A stop releases every wait at once (step 0 of [Stopping](#stopping)), so a waiting member neither blocks the grace period nor needs the hard stop.

**Compaction.**
- Summary compaction is a generation: metered, counted as a turn, refused before dispatch once a node is reached. It checks the message limit against the summarisation input, which can trip a member's message limit one message early.
- Native compaction is metered by the lever and checks active token and cost limits before dispatch, so a soft stop refuses it before the provider call. Under `CompactionAuto`, a native compaction that trips a node is caught. Auto logs "Native compaction failed" and falls back to summary compaction, which is refused before dispatch, and the error reaches the member. That costs one misleading warning, not an extra call.
- Compaction thresholds are about context windows, not budgets. A member near its share still compacts when its context fills.

**Approvals and monitors.** Approval, review and in-process sentinel model calls run with token, turn, cost and working limits suspended. Swarm caps, soft-stop gates and a reached sample limit of those kinds do not refuse them, and they never raise one, so they neither begin a held stop nor are stopped by it: one pending in a member during grace, or in a verifier while members run, still calls its model, bounded by grace and the hard stop; one in the final step's verification runs after grace has ended and is bounded only by the sample's time limit and any enclosing deadline. Their tokens and cost remain in the sample's usage and are unattributed in the ledger. The agent bridge still refuses new bridged requests and host-tool calls once it keeps a limit.

**Nested swarms.** A sample limit a nested swarm meets is held by both swarms ([Sample limits are held](#sample-limits-are-held), Nested swarms).

**Sample limit overrides.** An operator can retune the sample's time, token and message limits while it runs (`src/inspect_ai/util/_limit_overrides.py`). The swarm's derived caps are fixed at start. A token retune moves the watched stop itself, since the watch checks the sample's live limit, while the reported cap (the ledger's `caps`, `swarm_budget()`, the base of any split) keeps its start value. The derived time cap's timer still runs for the duration derived at start, while a time retune moves the sample's own deadline, so a cut below the swarm's time cap means the sample's time limit cancels the swarm first; grace is clipped against the time the sample has left when the stop begins. A message retune changes which conversations the sample's message limit refuses from the next check on, the final conversation included ([Not this design](#not-this-design)).

## Alternatives considered

**Ledger from model events.** Sum each member's `ModelEvent` usage, charging cache replays zero.
- No private fields.
- Before inspect-ai 0.3.296 it missed native compaction, which had no model event, and it needs every call to have an event in the right span.
- The lever is a node the swarm needs anyway for stopping, so its meter comes free. Events remain the source for counts.

**Metering cost in the token tree.** Pair each cost node with a token-tree node that shares its accumulator and checks it in the token check. The swarm did this until Inspect checked every tree in one pass.
- Before inspect_ai 0.3.295, a call that tripped a token node was charged to cost nodes but checked against them only at the next dispatch. The pair let the cap raise on the call that crossed it.
- Twice the nodes, and a call that crossed a pair raised both of its nodes in one error. Inspect's one check now gives a cost node the pair's timing.

**Stop by cancellation only.** Cancel members' scopes on every stop.
- Simplest, and fastest to stop.
- Every call in flight becomes unknown, so most capped runs would report lower bounds. The soft stop costs only a lever per member and a grace period.

**One shared stop node instead of a lever per member.** Lower a single node above all members.
- Equivalent for native members.
- A lever per member also meters each member, and can stop one member without touching the others.

**Use Inspect's `time_limit` for the swarm's time cap.**
- Exact, with no timer task.
- It cancels members outright, losing in-flight usage. The timer gives the time cap the same soft stop as the other caps.

**A swarm turn cap.**
- Natural for frameworks whose caps are turn caps.
- Turn counts are not comparable across arms with different per-call sizes. Not offered: use cost or tokens, or a sample turn limit, which already counts swarm-wide.

**Redistribute an exhausted member's unused share.**
- Uses the budget fully.
- It makes the split a dynamic policy rather than a fixed condition, and reintroduces the pool's starvation effects. Not chosen; a user who wants that wants `"pool"`.

**Derive cost and token caps below the sample's limits, with a reserve, and let a sample limit fail the swarm.** Stopping at, say, 95% of the sample's limits would make a sample limit rare and leave the final step room for model calls.
- The swarm arm would spend less than the single-agent arm it is compared with, so the arms would differ in budget as well as solver.
- The reserve covers overshoot only on a best-effort basis (the loose connection-slot bound above), and whenever it fails, or under `derive=False`, a sample limit would cancel the other members at once and throw away the run's evidence. Holding the limit makes the stop orderly at the sample's own limit, so cost and tokens need no reserve.

**Enter no node for a derived cost or token cap.** The watch would still stop the swarm, but the derived number would need a second reporting path in `swarm_budget()`, the ledger's `caps` and `overshoot`, and shares. An untested node is cheaper.

**A derived cap that meters and tests itself at `L - u`, beside the watch.** Float rounding or a floored token formula can put it over before the sample's node, so the swarm would stop on `swarm_cap` a call below the sample's budget and return normally.

**Put the watch in the derived cap nodes.** It would cover only the default budget: under `derive=False` and explicit caps the stop would begin only where an error is held, so a dropped error could end the run normally with an exactly reached limit unrecorded. It would also give `swarm_cap` two meanings. The swarm meter is present under every budget, so one rule covers all of them.

**Hold the limit and return normally.** Later solvers would run, but their model calls would be refused by the same limit, and Inspect's exit check records a limit only when it is exceeded, so a limit reached exactly would leave the sample with no limit recorded. Re-raising ends a swarm arm the way it ends a single-agent arm.

**Skip the final step when a limit is held.** Simpler to state, but it would also drop final steps that make no model call, such as an artifact task's test suite in the sandbox. Running the final step and holding its refusals keeps them, at the cost of a refused call, which is free.

**Hold only token, cost and turn limits**, the kinds Inspect's guarantee covers. A sample message limit reached in a member's own conversation also reaches the runtime as an error, and holding it gives the other members the same orderly stop; leaving it out would need a rule of its own for one kind.

**Let a held limit outrank a foreign error.** The sample would always show its limit, but a crash during the stop would be hidden behind it. Inspect ranks an error ahead of a limit where the two meet, and the swarm follows it.

**Remove `reserve`, or default it to zero, or derive the time cap from `grace`.** Removing it or zeroing it puts the derived time cap on the sample's deadline, so the sample's cancel scope would cut the stop off as it began, and removing it would make every logged `Budget` that names it fail validation on replay. Deriving the margin from `grace` ties two fields together and changes the time cap of every existing task.

## Compatibility and migration

- **inspect_ai internals used:**
  - `_TokenLimit`, `_CostLimit`, `_TurnLimit`, `_MessageLimit` and `_TokenLimit._usage`;
  - `_LimitData`, the snapshot `sample_limits()` returns after the solvers, which tells a scorer's swarm that there is nothing to watch;
  - `token_limit_tree.is_suspended()` and `cost_limit_tree.is_suspended()`;
  - `_get_model_info_direct()`;
  - `sample_active()`;
  - `Transcript._subscribe()`, which the ledger uses to follow model events and spans live, so a call's final usage and price are read even when a bounded transcript has evicted the event;
  - `_resume_checkpoint` on `sample_active().checkpointer`, which sets the ledger's `resumed`;
  - `_NoopCheckpointer`, the checkpointer inspect_ai gives a sample with checkpointing off, which the runtime's checkpoint refusal tests against.
  - `limit_scope_marker()` and `entered_inside()`, with which the member wrapper counts a nested swarm's nodes, swarm nodes entered inside the member, as its own when they share an error with its nodes. The runtime opens one scope for the whole swarm, so that the controller and the verifier count swarm nodes entered while the swarm runs in the same way.

  This is allowed (decision: Ransom, 2026-10-07). They are pinned by tests in this repository ([Testing](#testing)), so an inspect_ai change that breaks them fails CI here.
- **No inspect_ai changes for limits.** M1's two inspect_ai prerequisites, the registry types (AI-1) and the tool-state scope (AI-2), come from swarm-api.md and swarm.md, not from this design ([swarm-implementation-plan.md](swarm-implementation-plan.md#inspect_ai)). Raising for bridged members relies on the bridge's limit routing ([Bridged generations](#bridged-generations)). Combined limit errors, limits leaving tool calls, and a bridge that keeps every limit need the inspect-ai release the package's `inspect-ai` dependency floor in `pyproject.toml` names. Holding sample limits relies only on what Inspect guarantees a runtime ([How errors reach the runner](#how-errors-reach-the-runner)). The two observability changes in [open question 2](#open-questions) (AI-3 and AI-4) are optional; the ledger's completeness rules relax as they land.
- **`swarm()` arguments in the log.** `Budget` and a member's limits are logged as their fields, by swarm-api.md's rule, so they are part of the task identifier and are rebuilt on replay ([The budget parameter](#the-budget-parameter)).
- **Statuses, stop reasons and the ledger's meaning.** Member statuses include `sample_limit:<type>` and stop reasons `sample_limit`, which the operator's agent list shows as it shows the others. The ledger's fields and version are those of every other run; `stop_reason`, `ended_by` and `interrupted` mean what [Exhaustion and errors](#exhaustion-and-errors) says, and logs written before sample limits were held read the same. Analysis passes statuses and reasons through as strings, and the log viewer has no enumeration of them. Analysis that finds budget endings by `swarm_cap` must also look for held sample limits, and reads them from `ended_by`, not `stop_reason`: `ended_by` is `sample_limit:<type>` whenever the swarm held one, while `stop_reason` keeps the first stop's reason, such as `all_done` when the controller had already stopped and the final step then met the limit. What ultimately ended the sample is the sample's own recorded limit or error, since a foreign error outranks a held limit ([Exhaustion and errors](#exhaustion-and-errors)). A run that ends normally on exact spend records neither ([Sample limits are held](#sample-limits-are-held), Exact spend).
- **Eval logs.** The ledger is an evidence event and a store entry, both versioned; the event type is [swarm-event-types.md](swarm-event-types.md)'s, and limits add none. Swarm nodes write no `SampleLimitEvent`, so the log's sample-limit record and `SampleLimitEvent`s keep meaning a sample limit.
- **Checkpoint and resume.** On resume inspect_ai restores each member's history, transcript events and store and the sample's root limit nodes (`src/inspect_ai/util/_checkpoint/sample_runtime.py:147-225`), but not the swarm's bus and board state or its cap nodes. Members would remember a board that no longer exists, and swarm nodes would restart from zero, so a resumed swarm could overspend its cap. Resume is out of scope for swarms (swarm.md's [Not this design](swarm.md#not-this-design)), so a swarm refuses checkpointing: before any member runs, `SwarmRun.run()` raises `PrerequisiteError` if `sample_active().checkpointer` is not inspect_ai's no-op checkpointer, and the message says to turn checkpointing off for the task (decision: Ransom, 2026-10-29). It does not turn checkpointing off itself. The ledger keeps its `resumed` field and analysis its `swarm_resumed` column, so logs from versions before the refusal, which can have it true, read the same; a swarm that runs records `false`.

## Security

- **What reaches this code.** Model usage numbers and prices from providers, member names from the task's roster, and limit values from task parameters. Model output and tool arguments do not reach it; the ledger records numbers, statuses and model names, not content.
- **A member cannot raise its own budget.** Nodes, levers and shares live in the host process. A member's tools, including bridged tools and code in the sandbox, have no handle on them, and stop causes are set only by the runtime.
- **A held sample limit cannot be forged or used to extend the budget.** Holding recognises a sample limit by the identity of its node, which only Inspect creates; a model or a sandboxed tool cannot construct one, and agent code that raises its own `LimitExceededError` with no sample node in it stays foreign. Holding refuses nothing Inspect does not already refuse, and a member that catches the limit gains nothing: while the limit stays reached, every later dispatch it applies to is refused (a message limit per checked conversation, a token limit by its live value). A retune that raises the sample's limit lets later calls dispatch again, but it does not clear an error already held, which the swarm still raises.
- **Spending to deny the others.** Under `split="pool"` one member can spend the whole budget; that is the condition being measured. `"equal"` or weights bound each member when that is unwanted.
- **Log contents.** The ledger is JSON data in an evidence event, rendered generically ([swarm-event-types.md Security](swarm-event-types.md#security)).

## Testing

All runtime tests use mockllm with scripted outputs, usage and `ModelCost` set through `set_model_info()`. They need no network or Docker and run on asyncio and trio. They go in `tests/test_budget.py` (nodes, derivation, ledger) and `tests/test_swarm_limits.py` (controller behaviour through `swarm()`).

- **Pinned inspect_ai behaviour** (each spike above, as a test, so a change upstream fails here):
  - nested `working_limit` is not enforced;
  - `turn_limit(N)` makes N generations;
  - a call that trips a token limit is charged to cost nodes too (inspect_ai#6349, 0.3.288), and a child call that exhausts its token limit and crosses an enclosing `cost_limit()` raises one error holding both, the cost limit first;
  - an unpriced model is refused under a swarm cost node with a limit;
  - `run()` returns its own limit error when a task group in the agent raised it;
  - a `Limit` object cannot be entered twice;
  - a limit reached inside a tool that the tool call does not own leaves the call;
  - lowering a node's limit stops callers at their next call without cancelling in-flight calls.
- **Budget in the log:** a plan step logs `Budget(cost=10.0, split=(1, 2))` as its fields; `Budget.model_validate()` rebuilds it; two `eval_set` arms differing only in `split` or `reserve` get different task identifiers (swarm-api.md's identity test covers `Budget` as a whole).
- **Budget validation:** `ValueError` for each invalid field: NaN, infinite or non-positive caps; a reserve outside `[0, 1)`; negative or non-finite grace; non-positive or non-finite weights; a weight count that differs from the roster.
- **Derivation:**
  - caps from the sample's cost and token (with metering type, rounded down) limits minus usage so far, and from its time limit minus the reserve and usage so far;
  - derived caps without a reserve, the scorer's-swarm exception and the start-time refusal, in `tests/test_budget.py` and `tests/test_swarm_limits.py`; a 60-second sample time limit derives a cap and does not fail;
  - a warning for an explicit cap above the sample's remaining limit, and for a sample working limit;
  - `PrerequisiteError` for a member model without cost data under a cost cap.
- **Nodes:**
  - swarm nodes raise with their own messages, once for a call that crosses them, and write no `SampleLimitEvent`;
  - the cost cap stops the sequential child-exhaustion case on the call that crosses it, with one error holding the cap and the child's token limit, meters calls made under `suspend_token_limit()` exactly once, and leaves out the cost of calls made under `suspend_cost_limit()`;
  - a reached cap calls `stop()` before it raises;
  - a call in a nested swarm that reaches the sample's cost limit ends the sample with one `SampleLimitEvent`, whether each swarm derives its caps or not, and each swarm stops with `sample_limit`;
  - inspect_swe registry names are detected as bridged, and other agents as native;
  - a member's token, cost, turn, message and time limits are re-created per invocation with the same values and metering type. They work for `member(..., count=3)`, across two samples and on a second invocation, and stop the member with the right status.
- **Stopping:**
  - soft stop records every in-flight call and leaves no unknown calls;
  - a member making sequential model calls with token or cost metering suspended is running at the soft stop: its dispatched call completes and is recorded, and its next call is refused by the lever's stop gate;
  - grace expiry cancels a member stuck in a slow tool, counts its in-flight call as errored and clears `total_complete`;
  - grace is clipped to half the sample's remaining time;
  - the time cap stops members softly and leaves the final step its time;
  - each stop reason and member status is recorded, including a controller's own reason as `controller:<reason>`;
  - `stop()` is idempotent: a second member reaching the cap, or the timer firing during grace, leaves the first reason;
  - the order of step 0: once a stop has begun, `start()` raises and no member model call is dispatched (swarm-api.md's stop-ordering test), and, a member waiting in `swarm_wait` is released before grace starts;
  - a model call a controller makes while members run is metered by the runtime lever, counts against the swarm cap, and is refused once the lever is closed;
  - the runtime lever and members' levers stay siblings: under `leaderless`, which starts every member from its `run`, and under a staged controller that starts a member after an earlier one ends, each member's \$10 call is charged to its lever, the caps and the swarm meter but not to the runtime lever; with two verifier calls of \$10 each as well, the runtime lever reads \$20, the member levers \$10 each and the swarm meter their sum, and the runtime lever is entered once, with no single-use error on the second verification;
  - cancelling the controller at a `swarm_cap` stop leaves its started members running into grace.
- **Exhaustion:**
  - the swarm cap recovered when it arrives bare or in a group;
  - a cap or member limit reached in a member's tool call ends the member at once with its status, and in a background child's tool call ends that child alone while the cap node stops the swarm;
  - a limit error that combines the member's own limit, or its stop of itself, with a limit that is neither the member's nor a nested swarm's node nor a sample limit, such as a limit the member's agent code entered itself, is foreign, from the member's agent and from its background work; one that combines the member's limit with a nested swarm's cap stays the outer member's;
  - on trio, a cancellation grouped with errors loses the leaves the member owns (its limit, its stop of itself, the two combined, or its limit combined with a nested swarm's cap), from its agent and from its background work, and the leaves the controller or the verifier owns (a cap, and for the controller a `start()` refused as the stop began); the rest, a cleanup error and the cancellation, reaches the sample. A combined leaf holding a limit the agent entered itself reaches it whole, and a leaf one member raises with another member's limit is passed on as it is;
  - a nested swarm run by the controller or the verifier, whose call crosses its own cap and the outer swarm's, stops the outer swarm on its cap; the outer cap combined with a limit the controller's or verifier's code entered itself, or with its stop of itself, propagates;
  - a member whose model has no cost data, under its own cost limit, is refused its call and ends `errored`, failing the swarm;
  - a member limit, a share and a lever stop raised inside a custom agent's task group (grouped) give the same status as when bare, and siblings continue;
  - a group mixing a member's own limit with a foreign error re-raises only the foreign leaf;
  - `TerminateSampleError` and crashes propagate, with the swarm's own errors removed from mixed groups;
  - holding a sample limit at each site and through the watch, and what the swarm then raises and records, in `tests/test_swarm_limits.py`;
  - a sample time limit and a working-limit cancellation leave the ledger and the provisional answer written;
  - after M2, with the chain `verify` then `first`: member A submits and is verified-failed, member B submits during grace unverified, so A is provisional; a sample limit during finalisation's verification of B leaves A as the output with `provisional: true`, and without the limit B, verified, is the final answer;
  - the swarm's returned messages stay within a small sample message limit.
- **Splits:**
  - equal and weighted shares, and a member stopping on its share while others continue;
  - token shares that do not divide evenly sum exactly to the cap, with remainders by largest fraction then roster order; a token cap smaller than the roster is an error;
  - shares never redistributed;
  - errors for a split with no capped kind or wrong weights.
- **Ledger:**
  - members' levers sum with the runtime lever and the final meter to the swarm meter;
  - `unattributed` is non-negative and within tolerance for a run mixing two priced models;
  - a call made while token metering is suspended has its cost attributed to its member and its tokens unattributed; a call made while cost metering is suspended has its tokens attributed and its cost unattributed;
  - cache replays counted and charged zero;
  - native compaction (a test `ModelAPI` implementing `compact()`) is attributed to the member;
  - a native-capable test `ModelAPI` that generates only in the controller, or only in `synthesize`, is listed in `native_compaction_classes` and clears `total_complete`;
  - each of these clears `total_complete`: an unpriced call mixed with priced ones in one member; an unpriced model used only for native compaction; an unpriced approval model; two suspended approval calls through a mock router (`served_model_usage()`) that prices one serving model and not the other; a response with no usage, in a member, in the final step and in a controller call under the runtime lever; a cancelled `synthesize` call; a member hard-stopped by grace;
  - each of these, on a native-capable test `ModelAPI` the swarm also generates with, clears `total_complete`: a cancelled native compaction (an error event with no usage); a native compaction that succeeds without usage; a direct `Model.compact()` call from a custom agent that returns normally; a native compaction inside the driver whose reduction then fails, leaving no `CompactionEvent`; a custom native strategy whose class is named `CompactionSummary`; a model obtained through `get_model(..., memoize=False)`, through a context-managed `get_model()` that is evicted before the end, and through `get_model(existing_model)`, each compacting natively without usage while the member returns normally with one priced generation on that model;
  - a priced call's `ModelEvent` carries its `total_cost` (pins the in-place pricing the per-call check relies on);
  - a recovered transport timeout (an errored attempt, then a successful retry), a failure after streaming began, and a provider rejection each clear `total_complete`;
  - a run whose swarm generates only with models whose `ModelAPI` classes lack native compaction (mockllm only), with every call priced and no errored attempt, reports `total_complete`, even when a native-capable test `ModelAPI` class is loaded and the sample generated with it before the swarm;
  - under a bounded transcript, a generation's event the transcript has evicted is released while the swarm still runs: the ledger keeps only the classes of the models it saw.
- **deepagent:** a synchronous deepagent member with parallel subagent calls overshoots by its fan-out, within the connection-slot bound computed from the mock's `max_connections`.
- **Bridged members**, through a test agent that serves its generations through the bridge service's error forwarding and raises the limit the bridge kept once it exits, as `sandbox_agent_bridge()` does, so they run in portable CI (`tests/swarm_runtime.py`, `cli()`): a swarm cap, a share, a member limit and a soft stop give a native member's statuses, with no member cancelled and the call in flight at the soft stop completed and recorded; a bridged member's background work is drained as a native member's; a sample message limit it reaches ends the sample and is recorded in `ended_by`; with two overlapping generations, the first reaching a swarm cap and the second the sample's token limit, the sample limit ends the sample and is recorded in `ended_by`; and a CLI that compacts natively and retries twice after a swarm cap, a share, a member token limit or a member message limit makes no further compaction or generation; and under `Budget(derive=False)`, a call that reaches a member cost limit, an explicit cost cap, a cost share or a lever closed while it is in flight raises the sample's cost limit first and records it in `ended_by`, for native and bridged members alike, with a call below the sample's limit as a control; with derived caps, the call that reaches the cap and the sample's limit raises the sample's limit too; and a call that reaches an explicit cap and the sample's cost limit records one sample cost `SampleLimitEvent`, at the crossing, and stops the swarm with `sample_limit`. Three concurrent requests of a bridged member waiting for the model's one connection make one provider call when the first reaches the member's turn limit. When a retry finds a second limit reached after the member's first, the bridge keeps both, and the earlier entered leads: after a member cost limit, a token or cost cap gives `swarm_cap`; after a member token limit, the cost cap gives `swarm_cap`; a caller's token limit (holding the cost cap too) makes the member `errored` and is returned by the caller's `run()`, while the cap stops the swarm; and a sample token limit after a member cost limit ends the sample. A lever the controller closes after a kept member token error gives `stopped`, with cost metering suspended or not; the retry makes no call.
- **Bridged members, end to end** (Claude Code or Codex through inspect_swe, a swarm cap and a soft stop) need Docker and provider keys. They are marked slow and run by hand or on a schedule, never in PR CI.

## Implementation plan

All in inspect_swarm, as part of M1 ([Implementation plan](swarm.md#implementation-plan)). Each step is one PR, reviewed before the next. The steps interleave with [swarm-api.md's plan](swarm-api.md#implementation-plan) and [swarm-scoring.md's M1 PR](swarm-scoring.md#what-the-swarm-records) as noted.

1. **Swarm nodes and the budget parameter.** `Budget` as a frozen pydantic model with validation, cap derivation, the swarm node classes and meters (ownership, messages, per-call pricing), bridged detection, and the pinned-behaviour tests. Before swarm-api.md's step 3, whose `swarm()` signature takes a `Budget`. Files: `src/inspect_swarm/_budget.py`, `tests/test_budget.py`.
2. **Members and stopping.** The member wrapper with lever, shares, re-created member limits and leaf-by-leaf error classification; the runtime lever; `stop()` with step 0, soft stop, grace and hard stop; the time-cap timer; member statuses and stop reasons. With swarm-api.md's step 4 (the controller surface in the runtime), which starts members through this wrapper and passes the controller's reason to `stop()`. swarm-scoring.md's M1 PR follows it. Files: `src/inspect_swarm/_member.py`, `_swarm.py`, `tests/test_swarm_limits.py`.
3. **Exhaustion and the final step.** Recovery of own caps and propagation with own errors removed (both in step 2's wrapper), the synchronous `finally`, and the final meter around swarm-scoring.md's finalisation and provisional answer. Files: `_controller/_control.py`, `_ledger.py`, `_member.py`, tests.
4. **The ledger.** `MemberLedger`, `SwarmLedger`, event counting, reconciliation and claims, written as an evidence event and a store entry. Files: `_budget.py` (or `_ledger.py` if it grows), `_evidence.py`, tests.
5. **Splits and the sweep example.** Share nodes and validation, and a task example showing the three sweeps, `examples/budget_sweep.py`, which the docs' Budgets page links. Files: `_budget.py`, tests, `examples/budget_sweep.py`, `docs/budget.qmd`.

The order and plan ids of these steps are in [swarm-implementation-plan.md](swarm-implementation-plan.md#m1-pull-requests).

In M2 the communication deep dive's bus is closed from step 0 of `stop()` (M2-6), and after M2 verifier calls run under the runtime lever and the final meter; both are small additions to steps 2 and 3, made with that work.

## Open questions

1. **Settled: caps derive from the sample's limits by default, and the sample's limits stop the swarm in order.** A swarm arm spends to the same cost or token limit as a single-agent arm, and when a check raises the sample's limit the swarm holds it, stops in order, runs its final step and raises it, so neither the ledger nor the comparison pays for the other. Only the time cap keeps a reserve, since the sample's time limit ends the swarm by cancellation ([The budget parameter](#the-budget-parameter); [Sample limits are held](#sample-limits-are-held); [Alternatives considered](#alternatives-considered)).
2. **Propose the two inspect_ai observability changes alongside M1?** Without them, `total_complete` is false for any run whose swarm generated with an OpenAI or Anthropic model, even a fully priced run that never compacted, and for any run with an errored attempt such as a recovered rate-limit retry. The two changes are an event from `Model.compact()` at invocation, and a status code on errored model events. The first shipped in inspect-ai 0.3.296 (inspect_ai#6939); the ledger counts its events but has not yet replaced its capability rule with a per-call judgement. The ledger still reports lower bounds with exact counts, so analysis can proceed, but complete-expenditure claims would be rare. Recommendation: propose both as small, general inspect_ai PRs alongside M1. They add observability without changing behaviour, and the ledger's rules relax per call as each lands.
3. **How do urgent messages interact with limits?** [swarm-communication.md](swarm-communication.md#urgent-messages-and-steering) adds opt-in urgent messages that cancel a member's in-flight turn through a `Steer` item. This design does not yet cover how such a cancellation interacts with the soft stop, grace and hard stop, or how the ledger counts the cancelled call. Steering is future work, so this is left to be designed when urgent messages are implemented (decision: Ransom, 2026-10-13).

## Not this design

Adjacent problems noticed and left out, for Ransom to file if wanted:

- **Nested `working_limit()` is never enforced** (inspect_ai). Only the sample's root node is polled (`_limit.py:912-947`), so `run(agent, limits=[working_limit(t)])` silently does nothing.
- **Sample working time under concurrency** (inspect_ai). Waiting counts whenever any task waits, so concurrent agents queueing for connections drive working time towards zero. This affects deepagent's background subagents as well as swarms.
- **Native compaction events** (inspect_ai), shipped in 0.3.296 by inspect_ai#6939: `Model.compact()` now records a model event per attempt, completed with its usage, error or cancellation. The ledger still treats every run whose swarm generated with a native-compaction provider as incomplete; judging native compactions per call from these events is [open question 2](#open-questions).
- **Errored model events keep no status code** (inspect_ai). Recording the provider's HTTP status, and whether any output streamed, would let the ledger count a verified pre-inference rejection (such as HTTP 429) as zero spend instead of unknown.
- **Cost nodes missed every call that trips a token node** (inspect_ai), fixed in 0.3.288 by inspect_ai#6349, which records cost before the token check. From 0.3.295 (inspect_ai#6886) Inspect also checks cost nodes in the same check as token nodes, so a cost node raises on the call that reaches it.
- **`run()` did not catch grouped owned limit errors** (inspect_ai), fixed in 0.3.296 by inspect_ai#6951. The swarm's wrapper still classifies leaves itself, since it does not take `run()`'s ownership of limits agent code enters.
- **`CompactionAuto` swallows a `LimitExceededError` from native compaction** (inspect_ai) and logs it as a compaction failure before falling back.
- **Checkpoint and resume of nested limit nodes** (inspect_ai and inspect_swarm). Only sample roots are restored.
- **Per-member waiting time** for the latency metrics (inspect_swarm metrics work).
- **Holding a limit that is not the sample's when it is reached alone.** A caller's `run(swarm(...), limits=[token_limit(n)])` limit, or an outer swarm's cap or closed lever met by a swarm nested in one of its members, reached without the sample's limit, stays foreign: it cancels the swarm's members at once. Holding it too would give them the orderly stop.
- **A conversation that no longer fits the sample's message limit at copy-out** (inspect_ai). `as_solver()` copies the agent's messages to the task state before its output, under the sample's message limit, so a conversation that does not fit then raises that limit, the answer is not copied, and that error replaces any held one. Two ways reach it: a caller's message scope larger than the sample's (`as_solver(swarm(...), limits=[message_limit(10)])` with a sample message limit of 1), where the final conversation passes the swarm's assignment; and a live retune of the sample's message limit below the input's length, where `finalise()`'s assignment is refused and held and the input stays on the `AgentState`. The copy order is `as_solver()`'s and affects any agent. Nothing in this repo, its examples or its satellites uses the first configuration.
- **A warning for a model-calling final step under a derived budget.** A chain that ends with `synthesize` under derived cost or token caps does not synthesize when the run ends on its budget, unless the model cache answers the call and the other limit checks permit it. The swarm could warn at start; whether the warning would be noise for runs that usually end by submission is open.
- **An owner for callback background work.** Background work started by the controller, the verifier or the final step goes to the target it inherits: the sample's task group at top level, whose errors do not reach the runtime, and an outer member's owner when nested. No callback in the source, examples or satellites starts any ([swarm-background-members.md](swarm-background-members.md#not-this-design)).
