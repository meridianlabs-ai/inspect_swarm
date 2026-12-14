# Inspect Swarm: limits and budgets

## Overview

A swarm takes its budget the way a single agent does: from the sample's own limits. By default `swarm(budget=Budget())` reads the sample's cost, token and time limits when it starts. Its cost and token caps are what the sample has left of those limits, so a swarm arm can spend what a single-agent arm under the same limit can; its time cap holds back 5% of the sample's time limit (the reserve), so that the swarm can stop and run its final step before the sample's time limit cancels it. Optionally, the budget can also be split into fixed shares per member, which makes the split an experimental condition to sweep. Each member may also have its own limits, as any agent run under `run()` does.

The swarm stops in order, through one procedure: a soft stop that closes each member's stop lever, a grace period, and a hard stop that cancels what is still running ([Stopping](#stopping) has what each step guarantees and its exceptions). Bridged members such as Claude Code are stopped the same way as native ones. When the swarm meets the sample's own cost, token, turn or message limit, it holds that limit and stops in order ([Sample limits are held](#sample-limits-are-held) has the conditions, the final step and what the swarm then raises). The sample's time and working limits still end the swarm by cancellation, and which other errors escape it is [Exhaustion and errors](#exhaustion-and-errors).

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

- A tool call and a handoff own a limit error only when they own every limit in it: the limits entered inside them, any message limit (it measured the call's own conversation) and any limit with no `source` (`owned_by_call()`). An error they own becomes a `limit` tool error or handoff message; any other leaves the call, subject to Inspect's error selection among a tool stage's errors ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)).
- So a limit reached by a synchronous deepagent subagent (which runs inside deepagent's `agent` tool), or by any tool that calls a model, reaches the member wrapper only as those rules deliver it: not when the subagent's own `limits` or the call own it, and not when Inspect's error selection raises another error of the tool stage in its place ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)).
- Background work started inside a tool is not the tool call's: its errors reach the member's background owner ([Stopping](#stopping), Background work).

### Bridged generations

- `sandbox_agent_bridge()` runs its model service inside the bridged agent, so bridged generations run in the member's context and are checked against its limit nodes (`src/inspect_ai/agent/_bridge/sandbox/bridge.py`). The bridge answers a limit error to the CLI as an error reply, keeps the limits it is to deliver, refuses later requests and host-tool calls with them, and raises them in the agent's own task once the CLI has exited. What it keeps, refuses and raises, and when a cancellation or another error takes the kept error's place, is Inspect's ([limit-handling.md, The sandbox bridge](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#the-sandbox-bridge)).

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
- The runner classifies what escapes by Inspect's own rules, its exit check after the solvers included ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)); the `TerminateSampleError` handler in `_task_run_sample_attempt()` (`inspect_ai/_eval/task/run.py`) is where an `operator` limit is recorded. A swarm cap error that escaped would be logged as a sample limit.
- What Inspect guarantees a runtime about the sample's limits its agents reach, delivery and later refusal included, is its runtime contract ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)). The sample's time and working limits end the sample by cancellation.
- A scorer that runs after the solvers sees `sample_limits()` as snapshots (`_LimitData`), not live nodes: no sample limit applies to its calls. A scorer called during solving, through `score(state)`, sees the live nodes.
- `as_solver()` (`inspect_ai/agent/_as_solver.py`) copies the agent's messages and then its output to the `TaskState` in a `finally`, so it survives errors and cancellation. The message copy is checked against the sample's message limit.
- A sample cost limit requires cost data for the task's model and role models, checked before the eval starts (`inspect_ai/model/_util.py`). Models a member resolves for itself are not checked.

## Design

### The node tree

The swarm opens its own nodes between the sample's and each member's:

```
sample limits (Inspect)       token · cost · turn · message · time · working
└─ swarm meter                meter, no limit: the swarm's total (ledger) and the
   │                          sample-limit watch
   ├─ swarm caps              cost and/or token node: a testing cap stops the swarm, a derived one meters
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
- **cost and tokens:** the cap is what the sample has left, `L - u`; tokens are rounded down to a whole number and keep the sample node's metering `type`. A derived cost or token cap is entered as a cap node, so the ledger's `caps`, `split` and `swarm_budget()` read it as they read an explicit cap, but it tests nothing: it never raises and never begins a stop. The watch begins the stop when a model call's check finds the sample's limit reached ([Sample limits are held](#sample-limits-are-held), The watch), and a second test that meters from zero would part from the sample's node by float rounding or a floored token formula and stop the swarm a call early.
- **time:** the cap is `L * (1 - reserve) - u`, in seconds from swarm start, enforced by the runtime's timer ([Stopping](#stopping), Triggers). The sample's time limit cancels the swarm where it is, which no runtime can hold, so the reserve is what gives the stop and the final step a chance to run before that deadline. Grace is not subtracted; instead every stop's grace is clipped when a sample time limit exists ([Stopping](#stopping)), so a short time limit does not fail at start for want of grace. A derived time cap of zero or less, when the time already used leaves nothing after the reserve, is refused (below).

A swarm that a scorer runs after the solvers is the exception: there the sample's limits are snapshots that no call is checked against ([How errors reach the runner](#how-errors-reach-the-runner)), so nothing can be watched. Its derived cost and token caps are still what the sample had left, and each tests itself and stops the swarm with `swarm_cap`, as an explicit cap does; a derived token cap there meters all tokens, since a snapshot carries no metering type. [Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) documents this for users.

**Refused at start.** A derived cost or token cap of zero or less means the sample's limit of that kind is already reached. When a model call would find that limit (the sample's node is live and its kind is not suspended), the swarm raises the sample's own limit error by running the check a pre-dispatch check runs, before it enters any node or starts any member; it writes no swarm record or ledger, and the `SampleLimitEvent` Inspect's check emits appears as usual; whether an enclosing swarm then holds it is [Sample limits are held](#sample-limits-are-held), and at top level the runner records the sample's limit. When both kinds are reached, a live one is raised even if the other is suspended. Where no reached limit is one a model call would find (suspended, or a scorer's snapshots), and for a derived time cap of zero or less, the swarm raises `ValueError` naming the limit and the usage already spent.

An explicit cap larger than the sample's remaining limit is allowed, with a warning; an explicit token cap is compared only with a sample token limit that meters the same tokens, so `Budget(tokens="output:2000")` under an all-token sample limit draws none. For time it says the sample's limit will end the swarm first, without a final step. For cost and tokens it says only that the sample's limit can stop the swarm first and that, once it is reached, further calls to the model provider are refused, the final step's included: which limit is reached first depends on prior spend and token formulas. No warning is logged where the sample's limit cannot end the swarm (its kind is suspended, or the limits are a scorer's snapshots).

Under `derive=False` nothing is derived: a cap left `None` is no cap, as it is under a sample without that limit, an explicit cap is checked and applied as above, and `reserve` has no effect. The sample's token, cost, turn and message limits stop the swarm as under the default budget, ([Sample limits are held](#sample-limits-are-held)); its time and working limits cancel it. A swarm cap stops the swarm even when its error is caught ([Stopping](#stopping)). A split with neither a cost nor a token cap is refused at start, as it is under a sample without those limits. A sample cost limit still needs cost data for every member's model (**Cost data** below), since Inspect refuses a call to an unpriced model under it.

This is what makes the cap one sample-level number: a task sets `cost_limit=B` once, and the single-agent arm, the epochs arm and the swarm arm all read it and can all spend to `B`, each ending on that limit when a check raises it. The other limit kinds a task can set do not derive caps:

- a sample **turn limit** already applies swarm-wide, because turns are recorded on every ancestor;
- a sample **message limit** applies to each member's conversation separately (leaf-only);
- a sample **working limit** is accepted but is unreliable under a swarm ([Each limit kind](#each-limit-kind)), so the swarm logs a warning at start when one is set.

**Cost data.** When a cost cap applies, or under `derive=False` a sample cost limit, the swarm checks at start that every member's configured model has cost data (`_get_model_info_direct(model).cost`), mirroring Inspect's own check for the task's models, and raises `PrerequisiteError` otherwise. A model a member resolves at run time (a subagent's model, for example) cannot be checked in advance. While a swarm cost cap, cost share or member cost limit is active, Inspect refuses its calls with `UnmeteredCallError`, which is not a limit error. Under meters and levers alone, whose limit is `None`, its calls are counted as unpriced ([The ledger](#the-ledger)).

### Swarm nodes

The swarm never uses Inspect's own node classes for its stopping rules; it subclasses them. `SwarmTokenNode(_TokenLimit)` is the token-tree node and `SwarmCostNode(_CostLimit)` the cost-tree node. For re-created member limits there are also `SwarmTurnNode(_TurnLimit)` and `SwarmMessageNode(_MessageLimit)`. Each overrides only the method that raises: `_check_self`, or `check` for the message node, which has no ancestors to check. A member time limit is a `SwarmTimeNode(_TimeLimit)`, created fresh per invocation: it pauses while the member is held at a turn boundary ([swarm-turn-seam.md](swarm-turn-seam.md)) and is otherwise Inspect's time limit, raising where it was entered, in the member wrapper, not in the sandbox service.

**Cost is metered in the cost tree.** Every swarm node that limits or meters cost is a `SwarmCostNode`: the cost cap, each cost share, each re-created member cost limit, and the cost-tree node of each meter. Inspect records a call into the token and cost trees and then checks every tree in one pass ([Each limit kind](#each-limit-kind)), so one check raises one error holding every testing limit it finds reached, listed by entry, the earliest first, and a reached testing cost node refuses every later call before dispatch. Which swarm nodes test is in [The budget parameter](#the-budget-parameter) and Cap stop below; which error the runtime keeps when the watch has already held one is [Sample limits are held](#sample-limits-are-held). A `SwarmCostNode` also keeps the part of its cost recorded while token metering alone was suspended (`suspend_token_limit()`), for the ledger. A call made while cost metering is suspended (`suspend_cost_limit()`) adds to no swarm cost node: no cost cap, share or member cost limit counts it, and the ledger leaves its cost unattributed.

**Meters.** The swarm meter, each lever and the final meter are a `SwarmTokenNode` and a `SwarmCostNode` with no limits. The token-tree node meters tokens for the ledger and counts unpriced calls (`total_cost` is `None`); the cost-tree node meters cost. The token cap and token shares are single `SwarmTokenNode`s with a token limit. Unpriced calls add no cost and are counted separately (the ledger reports them). Under a swarm cost node with a limit, Inspect refuses them before dispatch; under meters and levers, whose limit is `None`, they run and are counted.

Swarm nodes differ from Inspect's in three more ways:

- **Ownership.** Each has an owner: the swarm, or one member. The runtime recognises its own errors by `source` identity against the nodes it created, split into *shared* nodes (swarm meter, caps, runtime lever, final meter) and *member-owned* nodes (that member's lever, shares and re-created limits). Which errors are the runtime's, which it holds and which are foreign is decided where an error leaves a member, its background work, the controller or the verifier ([Exhaustion and errors](#exhaustion-and-errors), Classification).
- **Cap stop.** An explicit swarm cap, when exceeded, first calls the runtime's `stop("swarm_cap")`, for a native or a bridged member and for the controller (`_budget.py`, `SwarmNode.exceeded`), and only then raises. So the swarm stops even when the error never leaves the member: background work ends alone on it, and agent code can catch it ([Stopping](#stopping), Triggers). A derived cost or token cap tests nothing ([Deriving caps](#the-budget-parameter)), except in a swarm a scorer runs after the solvers, where it tests itself as an explicit cap does.
- **Messages.** When exceeded they raise `LimitExceededError` as usual, with the kind's `type`, except the lever, which raises `type="custom"`. The message names the swarm and the reason ("Swarm cost cap reached", "Stopped by the swarm: verified answer"). Apart from a member's `SwarmTimeNode`, which writes Inspect's time-limit event when it expires, they write no `SampleLimitEvent`, which the viewer would show as a sample limit; the runtime's ledger records the stop instead, in its store entry and evidence event ([Ledger](#the-ledger)).

The swarm meter also watches the sample's cost and token limits, so that the stop begins on a model call's check that finds one reached ([Sample limits are held](#sample-limits-are-held), The watch).

**Bridged members.** A node raises for a bridged member as for a native one: the bridge raises the limit in the bridged agent's own task ([Bridged generations](#bridged-generations)), so it reaches the member wrapper as a native member's does, and the nodes need not know which members are bridged. What the bridge keeps and raises is Inspect's ([Bridged generations](#bridged-generations)); [Interactions](#interactions), Bridged members, lists where the outcome differs from a native member's. The swarm still records which members are bridged:

- `member(agent_or_factory, bridged=None)` takes an explicit `bridged: bool | None`, a field of the `Member` record.
- With `None` (the default), the member counts as bridged when its agent's or factory's registry name is in the `inspect_swe/` namespace (`registry_info(...).name`, read from the record before any agent is built; extension packages register as `package/name`, `inspect_ai/_util/registry.py`). That covers all of inspect_swe's agents, headless and interactive. Every other agent counts as native.
- The ledger records it, the metrics give a bridged member no tool-call run, since its CLI's tool calls leave no tool events, and `swarm()` refuses a bridged member beside a custom channel that has records ([swarm-communication.md Bridged members](swarm-communication.md#bridged-members)).

The wrapper sets a `current_member` ContextVar so the member's tools and `swarm_budget()` know which member they act for.

The lever is a meter. It never raises until the runtime stops the member, which closes a stop gate on both its nodes. The cost-tree node's gate raises on every check of the cost tree. The token-tree node's gate raises only while cost metering is suspended, when Inspect skips the cost tree, so one check raises the lever once. Inspect checks every tree that is not suspended before each dispatch and after each call, whatever the call's cost, so the member's next call is refused before dispatch and a call in flight raises when it returns, after it is recorded. This holds for a call made while token or cost metering alone is suspended. A call made with both suspended (`suspend_limits()`, as approval, review and in-process sentinel calls are) is not refused.

Its token-tree node's `ModelUsage` and its cost-tree node's cost are the member's meter for the ledger. The ledger reads the `ModelUsage` from `_TokenLimit._usage`.

The sample's own nodes are untouched: the swarm reads them, through the watch and by the identity of the nodes in an error, but never changes them. Which sample limits the swarm holds, and so stops on, is [Sample limits are held](#sample-limits-are-held).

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
- Errors from `run` and from verification are classified where they leave it ([Exhaustion and errors](#exhaustion-and-errors), Classification): the runtime lever is the controller's and the verifier's own node, and the controller's `start()` refusals raised because a stop had begun are removed.

### What each kind does in a swarm

| Kind | Swarm cap | Member limit | Split | Notes |
|---|---|---|---|---|
| cost | yes (`Budget.cost`, a cost node) | yes | yes | Recommended for comparisons, and required when members use different models. |
| token | yes (`Budget.tokens`, any metering type) | yes | yes | For single-model swarms or unpriced models. |
| time | yes (`Budget.time`, a runtime timer) | yes | no | A member time limit cancels the member, so its in-flight calls are unknown. From M2-5 it cancels the member's agent only; its background children then get the drain's grace ([swarm-background-members.md](swarm-background-members.md#budget-member-limits-and-the-ledger)). |
| turn | no | yes | no | A sample turn limit is swarm-wide. |
| message | no | yes | no | Per conversation: a member without its own message limit is checked against the enclosing one, conversation by conversation. There is no pooled swarm-wide message cap. |
| working | no | rejected (`ValueError`) | no | Never enforced below the sample, and collapses under contention. |

- **Member limits** come from `member(agent_or_factory, limits=[...])`, a field of swarm-api.md's `Member` record, which logs each limit by kind and value (with the metering type, for tokens) and rebuilds it with the matching Inspect factory on replay ([swarm-api.md](swarm-api.md#members)). `member()` raises `ValueError` for a `working_limit`. The runtime reads each object's value (and metering type, for tokens) and creates fresh nodes from them on every invocation, which the member wrapper enters before it builds the member's conversation ([Stopping](#stopping), "Member wrapper and statuses"): a `SwarmCostNode` for cost; a `SwarmTokenNode`, `SwarmTurnNode` or `SwarmMessageNode` for tokens, turns and messages; and a `SwarmTimeNode` for time (above).
- **The task's objects are never entered.** Limits are single-use ([Limit trees](#limit-trees)), so entering the task's objects would fail on a second member from `member(..., count=k)`, on the next sample, or on a second invocation. Re-creating them per invocation is what deepagent does for its subagents.

### Splits

`Budget.split` divides each capped kind among the k members:

- `"pool"` (default): no share nodes. Members draw on one budget, and a member may spend all of it. This is the team@k arm of swarm.md's first eval question.
- `"equal"`: every member has weight 1.
- A tuple of weights, one per member in roster order.

Allocation, with weights `w_i` summing to `W`:
- **Cost:** member i's share is `cap * w_i / W` dollars (a cost node).
- **Tokens:** shares are whole numbers that sum exactly to the cap. Each member first gets `floor(cap * w_i / W)`. The remaining tokens go one at a time to the members with the largest fractional parts, ties broken by roster order.
- **Zero shares:** every share must be positive as stored. A token share of zero (a cap too small to split among the roster by its weights) or a cost share that rounds to zero dollars (a weight too small a fraction of the total) is a `ValueError` at start, naming the cap.

A member whose ending is decided by its share's error stops with the status `share` (which leaf decides is [Exhaustion and errors](#exhaustion-and-errors), Classification; a member that spends exactly its share and returns keeps its return's status), and its unused share is not given to others, so the split is a fixed experimental condition. A split with no capped kind is a `ValueError`. Shares nest under the swarm cap, so the cap still binds when shares add up to more than the cap because of overshoot; under a derived cap the sample's limit binds ([Deriving caps](#the-budget-parameter) has the scorer's-swarm exception).

### Stopping

Every stop goes through one runtime method, `stop(reason)`. The first call wins: it records its reason and runs the procedure below, and later calls (a second member reaching the cap, the timer firing during grace) are no-ops. Reasons are a closed set: `all_done`, `submitted`, `verified`, `swarm_cap`, `swarm_time`, `sample_limit`, `quiescence` and `operator` ([swarm-operator-intervention.md](swarm-operator-intervention.md)). A controller may also return its own string, recorded as `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)).

swarm-api.md fixes the steps around the soft stop, so that nothing starts once a stop has begun:

0. **Close, synchronously.** Before its first await, `stop()` marks the swarm as stopping, so the controller's `start()` raises `RuntimeError` from then on (a refusal the runtime removes from `run`'s errors, so a controller that resumed and met it ends with the stop; [Exhaustion and errors](#exhaustion-and-errors), Foreign errors); from M2 it also closes the bus, which releases every member waiting in `swarm_wait` ([swarm-wait.md](swarm-wait.md#when-a-wait-ends-without-news)). For a stop the controller did not request (`swarm_cap`, `swarm_time`, `sample_limit`, `operator`), it cancels the controller's `run`, which runs in a scope of its own and cancels no member.
1. **Soft stop.** For every member still running, close its lever's stop gate. A member, native or bridged, is refused at its next check of a tree that is not suspended (before dispatch, or when its in-flight call completes), including calls made while token or cost metering alone is suspended, so calls already in flight finish and are recorded; a call made with both token and cost metering suspended is not refused ([Swarm nodes](#swarm-nodes), the lever). A member held at a turn boundary is the exception: its callback chain is cancelled at once, a model call in flight in it included, as [swarm-turn-seam.md](swarm-turn-seam.md) designs it.
2. **Grace.** Wait until every member has ended and every pending verdict on a submission has been taken, or the effective grace has passed. Effective grace is `Budget.grace`. When the sample has a time limit, it is clipped to half the sample's remaining time at the moment of the stop, so the final step has a chance to run in the other half; cancelled members' cleanup, which the hard stop waits for, can still use some of it.
3. **Hard stop.** Cancel the cancel scope of every member still running, and any in-run verification still pending, whose submissions are left unverified. Calls they have in flight are cancelled, and the ledger then reports the totals as incomplete ([The ledger](#the-ledger)).
4. **Finalise**, outside the caps ([The final step](#the-final-step)): with `first` in M1; in M2 with the controller's choice if it made one, else its `final` rule (`first` or `last`); after M2 with its choice or its final-answer chain.

Members that end during grace still get their statuses, evidence and `MemberEnded` events, but no controller acts on them. Members never started stay `pending`.

**Background work** (from M2-5). A member's `background()` work runs in an owner the swarm keeps for that member, inside the member's cancel scope ([swarm-background-members.md](swarm-background-members.md)). When the member's agent returns, the owner is drained by the same rule as a stop: the member's lever is closed with the reason `member_ended`, its children get up to the effective grace to finish the calls and tool calls they have in flight, and what is left is then cancelled and awaited. Only then does the member end ([The drain at member end](swarm-background-members.md#the-drain-at-member-end)). The procedure above reaches children through the owner unchanged ([At the swarm's stop](swarm-background-members.md#at-the-swarms-stop)): a draining member is running, so the soft stop finds its lever already closed, grace waits for its children, and the hard stop cancels them with the member's scope.

Why a soft stop:

- It keeps in-flight usage known: the soft-stop spike recorded every call, where cancelling would have left 3 of 9 unknown.
- It bounds overshoot the same way a reached cap does, by the calls holding a connection slot ([Overshoot](#overshoot-and-connection-slots)), plus native compactions already dispatched in their own pool.
- It needs nothing from inspect_ai beyond the limit setter.

Grace bounds members that are inside a long tool call (a test suite in the sandbox) when the stop arrives. A member stopped while a tool call is running ends at once if a nested model call meets the closed lever, since the lever's error leaves the tool call, and otherwise at its next generate. A member blocked in `swarm_wait` (M2, [swarm-wait.md](swarm-wait.md)) is released by step 0, so it does not spend the grace blocked in a tool. Grace does not bound a bridged member's cleanup after cancellation: the bridge kills its proxy in a shielded scope (`inspect_ai/agent/_bridge/sandbox/bridge.py`), which the hard stop waits for.

Triggers:

- **Explicit token and cost caps** trip themselves. A cap node calls `stop("swarm_cap")` when it is reached, for a native or a bridged member and for the controller, so the stop begins even when the cap's error never reaches the wrapper: a background task ends alone on it, and agent code can catch it and return normally, keeping the status its return gives. A member that receives the cap's error ends as its classification gives ([Exhaustion and errors](#exhaustion-and-errors), Classification), and which stop comes first when the same check also reaches the sample's limit is [Sample limits are held](#sample-limits-are-held), Which reason. The other members would trip the reached cap at their next dispatch anyway, and the soft stop makes that uniform.
- **The sample's limits.** A held sample limit calls `stop("sample_limit")`, which sets the reason only if no stop has begun ([Sample limits are held](#sample-limits-are-held)). A derived cost or token cap starts no stop of its own, outside a swarm a scorer runs after the solvers ([The budget parameter](#the-budget-parameter)).
- **The time cap** is a timer task in the runtime's task group, not an Inspect `time_limit`. It calls `stop("swarm_time")`, so the time cap gets the same soft stop. The sample's own time limit stays a hard stop around everything.
- **Controller stops.** A controller requests a stop by returning from its `run` with a reason: `submitted`, `all_done`, `verified` or `quiescence` (the built-in `leaderless`: `submitted` at the first submission by default under a chain led by `first`, `verified` at the first passing submission by default under a chain led by `verify`, `quiescence` when every member has ended or is idle and at least one is idle, else `all_done` when every member has ended), or its own `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)).

**Member wrapper and statuses.** The wrapper does not call `run()`. `run()` builds the member's `AgentState` from its input before it enters its limits (`run()` in `inspect_ai/agent/_run.py`), so the input and preamble would be checked against the sample's message limit, not the member's; and it copies the input into a state of its own, so when an error escapes it the caller loses the agent's output (swarm-scoring.md's [Terms](swarm-scoring.md#terms)). So the wrapper enters the member's nodes itself, then builds the member's conversation on the `AgentState` the runtime keeps for the member, as `as_solver()` keeps one, opens the member's agent span and calls the agent on that state. Entered first, a member message limit replaces the sample's for that conversation from its first message, above or below it. A member's limit error reaches the wrapper as Inspect delivers it through any tools and subagents between them ([Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs)), and the wrapper classifies an error that leaves the agent itself ([Exhaustion and errors](#exhaustion-and-errors), Classification). It enters a limit scope of its own (Inspect's `limit_scope_marker()`) around the member, so that the limits entered inside it, by its agent or its background work, record it. The wrapper is `run_member()` in `src/inspect_swarm/_member.py`; `tests/test_swarm_limits.py` and `tests/test_member.py` cover the statuses below. The agent's ending gives the status: a normal return `submitted` or `unsubmitted` (below), `stopped` after an end request, a hard stop of the agent `cancelled`, and an error the status its classification gives; a hard stop that cancels only background work after the agent returned leaves the agent's status.

**The member's ending** is decided after its drain, when the member ends: it is the status the agent's ending gave, unless the drain or the member's end changes it. An end request made during the drain turns `unsubmitted` into `stopped`; a turn-boundary callback registered too late to run makes the member raise ([swarm-turn-seam.md](swarm-turn-seam.md)); and when the wrapper raises, from the agent or the drain, the runtime records `errored` for an ordinary exception and `cancelled` when what it raises still holds a cancellation. The runtime then queues the member's `MemberEnded`; the member's output is the output on the `AgentState` the runtime keeps for it, either way.

Member statuses are a closed set: `submitted`, `unsubmitted`, `stopped` (soft stop), `share`, `member_limit:<type>`, `swarm_cap`, `sample_limit:<type>`, `cancelled`, `errored`. swarm-api.md's `MemberHandle.status` and swarm-scoring.md's record use this set unchanged. `unsubmitted` is a normal return whose `output.stop_reason` is `content_filter` or `model_length`, which is how `react()` returns after three refusals or an unhandled context overflow rather than a submit, and any normal return of a persistent member, which answers without returning ([swarm-persistent-members.md Endings](swarm-persistent-members.md#endings)); `submitted` is any other normal return of a member that is not persistent, and a persistent member stopped or ended while idle or at the boundary after an answer, which is the scoring deep dive's submission (M1-9 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m1-pull-requests); [swarm-lean-open-problems.md](swarm-lean-open-problems.md#6-m1-tighten-submitted-m2-document-stopping-on-the-first-proof)). Each member's status and stop cause go into its evidence and the ledger.

**The wrapper with background work** (M2-5; [swarm-background-members.md Entering the owner](swarm-background-members.md#entering-the-owner)). Inside the tool-state scope and the member's cancel scope, the wrapper enters the member's owner, and enters the member's nodes inside it, so the member's time limit cancels the agent and not its children. If building a factory-form member's agent started background work, the wrapper refuses it with a `RuntimeError` naming the member, which is foreign. When the agent returns, its status is worked out as above and kept; the wrapper then drains the owner before the member ends. A child's error is classified in the owner, over the member's nodes and the swarm's caps ([Exhaustion and errors](#exhaustion-and-errors), Classification), which says when the child ends alone and when its error ends the member as a raise from its agent does. Since a testing cap's error that is the child's whole error ends only that child, only the cap node, which starts the swarm's stop when it is reached, can stop the swarm on it ([Cap notification at the cap node](swarm-background-members.md#cap-notification-at-the-cap-node)).

### Exhaustion and errors

The runtime runs members in its own task group inside the swarm nodes. It handles what ends a member, the controller, the verifier or the final step as follows; `SwarmRun` in `src/inspect_swarm/_controller/_control.py` holds the mechanics, and `tests/test_swarm_limits.py` covers each case.

**Classification.** Ownership is decided once, where an error leaves a member's agent, one of its background children, the controller or the verifier, and the runtime does not judge it again. Each of these sites splits the error into its leaves, a group's at any depth, and sorts each leaf (`take_held()` and `owns()` in `src/inspect_swarm/_background.py`, `classify_errors()` in `src/inspect_swarm/_member.py`):

- **Held:** a leaf that holds one of the sample's own limits, whatever else it holds ([Sample limits are held](#sample-limits-are-held)).
- **The site's own:** a leaf that is wholly the site's (`owns()`): its `source` is one of the swarm's caps or the site's own nodes (a member's lever, shares and re-created limits; the runtime lever for the controller and the verifier), and each limit it combines (`LimitExceededError.limits`) is one of them, a nested swarm's node (a swarm node entered inside the site's limit scope: the member's, or the swarm's for the controller and the verifier), or, at a member and its background work, a stop of itself. A *stop of itself* is a `LimitExceededError` with `type="custom"` and no `source`, which an agent raises to stop itself (M2-2 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m2-pull-requests)). An error holding only such stops, bare or grouped, ends the member `member_limit:custom` when it leaves the member's agent, and ends only the child when it leaves a background child; combined with the member's own limits, it leaves the status to them. The controller and the verifier never count it as theirs.
- **Foreign:** every other leaf: a crash, `TerminateSampleError`, or a limit error that holds any other limit (one agent code entered itself, a caller's, an outer swarm's), which makes the whole leaf foreign, so that it reaches that limit's owner.

The held leaves are held and the site's own are removed. What is left, the foreign leaves and any cancellation trio grouped with them, is raised, a single leaf bare and several as a group. The controller also removes the `start()`, `wake()` and callback refusals raised because a stop had begun, so a controller that resumed just as the stop began ends with the stop. The site then ends:

- **Nothing left to raise.** The site ends as on its own limit. A member's agent ends `sample_limit:<type>` when a leaf was held ([Sample limits are held](#sample-limits-are-held), Attribution); else `swarm_cap` when a cap's leaf was among its own; else with the status its first own leaf gives, such as `share`, `stopped` or `member_limit:<type>`. The member's published status, and whether it drains, then follow the member-ending rule ([Stopping](#stopping), Member wrapper and statuses). A background child ends alone, and its siblings and the member's agent continue. The controller's `run` ends, and a verification leaves its submission unverified.
- **Something left to raise.** It propagates. The controller raises it inside its own cancel scope, which absorbs that scope's cancellation, so only what is left beyond the stop's cancellation leaves the controller. A member raises it without draining, and its status is that of a raise ([Stopping](#stopping), Member wrapper and statuses). From a background child it cancels the member's agent and the other children and leaves the owner, where the member wrapper treats it as foreign; a remainder that is only a cancellation is re-raised as the child's cancellation. A held leaf beside it is still held, so the swarm's stop has begun, but the held limit does not decide how the site ends.

A group that reaches classification holding only limit errors, and that is not an `ExceptionGroup` (only task code builds one, by subclassing `BaseExceptionGroup`), is refused with a `TypeError` at a member, the controller and the verification of submissions, in the run and in the final step's retry, after its limits are held, when classification leaves nothing else to raise (a foreign leaf left beside them is raised instead); an artifact task's final verification holds its limits without that refusal (decision: Ransom, 2026-12-11). `tests/test_swarm_limits.py`, `tests/test_background.py` and `tests/test_background_members.py` cover each case.

**Own nodes.** No error whose limits are all the swarm's leaves a member wrapper, bare or grouped. Shared caps become a `stop()`, called by the cap node when it is reached, and member-owned nodes become a status. So a cap whose error agent code caught still stops the swarm, even when the member or controller then returns normally.

**Foreign errors** propagate from the site that classified them (Classification, above). The task group cancels the other members, so their in-flight calls become unknown, and the final step does not run. The runtime re-raises the task group's exception as it is, a single exception bare and several as a group, as `collect()` does, and the swarm raises it to its caller ([Sample limits are held](#sample-limits-are-held), What the swarm raises). Who takes it there is Inspect's ownership ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)). A combined limit error that holds a foreign limit and no sample limit propagates whole; if it reaches the runner, Inspect's classification can record that limit rather than an error ([How errors reach the runner](#how-errors-reach-the-runner)).

**Cancellation from outside** (the sample's time or working limit, an operator interrupt) arrives as a cancellation. The runtime skips grace and the final step; it still awaits the members' own cleanup, such as shielded reaping under users isolation.

**What the swarm raises** is in [Sample limits are held](#sample-limits-are-held), What the swarm raises, with the precedence of a foreign error, a held limit and a write failure.

**On every exit path** of a swarm that started, past the checks it makes at start, the runtime writes the record and the ledger in a synchronous `finally` (the output was already set on the `AgentState` as submissions and verdicts arrived, or when finalisation settled the answer); a swarm refused at start writes none of them. Transcript events and store writes are synchronous (`transcript()._event()`, which `transcript().info()` also calls), so they run even during cancellation. The ledger records how the swarm ended:

- `stop_reason` keeps the reason of the swarm's own stop, the first `stop()`, so a sample limit reached during another stop leaves it unchanged. The one exception is an `operator` stop, which the ledger drops to `None` when the run fails or its record or metrics cannot be written, since an operator's stop can reach a run as it tears down (decision: Ransom, 2026-11-05; [Analysis: The ledger](../docs/analysis.qmd#the-ledger)).
- `ended_by` names the first held sample limit ([Sample limits are held](#sample-limits-are-held), Attribution). With nothing held it is best-effort attribution, as far as the direct evidence establishes one cause: an outside cause the sample shows (its recorded limit, a limit a sandbox service routed to it, its time node or its interrupt), as `sample_limit:<type>` or `operator`; else `unknown` when an outside cause may have ended it but the evidence does not settle it, such as a foreign failure during cleanup beside a visible deadline; else None. `_exhaustion()` and `SwarmRun`'s accounting in `src/inspect_swarm/_controller/_control.py` hold the branches. Attribution is limited to direct evidence on purpose: the runtime does not read exception contexts or compare deadlines to order a crash and a cancellation, and better attribution, if needed, belongs in Inspect.
- `interrupted` is set only when a foreign error or an outside cancellation ended the swarm. Held limits alone, including one that ended the final step, leave it false, so `total_complete` can hold for a run that ended on a sample limit. Whether the swarm stopped in order is read from `interrupted` and the members' statuses.

Member limits are not exhaustion. The wrapper records them as statuses, and the member's siblings continue.

The runtime keeps the swarm's own `AgentState.messages` to the task input plus the final assistant message. Member conversations live in their spans, the lanes of the swarm's timeline. A concatenation of members' conversations would be checked against the sample's message limit when `as_solver()` copies it ([How errors reach the runner](#how-errors-reach-the-runner)).

### Sample limits are held

A *sample limit* is one of the sample's own token, cost, turn and message nodes, the roots `sample_limits()` returns, recognised by identity. A limit error is held when any of its limits is a sample limit, whatever else it holds: the swarm's caps, shares, levers and member limits, a nested swarm's nodes, a limit agent code entered (a member's `run(child, limits=[...])`, a deepagent subagent's), or a limit entered outside the swarm (a caller's `run(swarm(...), limits=[...])` limit, an outer swarm's cap). Holding adds the orderly stop and changes nothing about who owns the error: Inspect's ownership and error-selection rules ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)) decide whether an error reaches a holding site at all, inside the swarm, and who takes it once the swarm raises it again, outside it, a tool or handoff between a nested swarm and its outer swarm included. The rules below apply to the errors that reach a holding site and to the limits the watch sees.

**Where.** Every site that classifies an error holds ([Exhaustion and errors](#exhaustion-and-errors), Classification): the member wrapper, the member's background owner, the controller and the verifier. So do the result contract's `answer_key` (a key that reaches a sample limit leaves the answer with no key) and a catch around the whole final step, which take the held leaves out and raise the rest. Holding keeps the error as raised, with every limit in it.

**What holding does**, synchronously: the runtime keeps the error if it is the first held, and calls `stop("sample_limit")`, which, as every `stop()`, does nothing once a stop has begun. When nothing else is left to raise, the site then ends as on its own limit ([Exhaustion and errors](#exhaustion-and-errors), Classification); the key leaves its answer with no key, and the final step ends ([The final step](#the-final-step)). When something else is left, that propagates and decides the outcome, and the limit stays held. A held error never fails the swarm by itself. The watch holds a sample cost or token limit the same way, on the check that reaches it, so an error held twice is harmless.

**The watch.** Under every budget, on every model-call check on which the swarm finds the sample's cost or token limit reached, it begins its `sample_limit` stop and holds the limit, even if the error then reaches no holding site. A swarm a scorer runs after the solvers has no watch, since the sample's limits there are snapshots. `MeterNodes.watch()` in `src/inspect_swarm/_budget.py` installs it, and `tests/test_swarm_limits.py` covers it.

**Which reason.** The first `stop()` sets `stop_reason`. When one call reaches a cap and the sample's limit, either stop can come first, so the reason can be `swarm_cap` or `sample_limit`; what the ledger records beside it is [Exhaustion and errors](#exhaustion-and-errors), On every exit path.

**Attribution.** A member's agent that a held limit ends is `sample_limit:<type>`, and the ledger's `ended_by` names the first held limit as `sample_limit:<type>`; both take the `type` of the error as it was held, its top-level `type`, with no promise about the order of the limits inside it.

**What holding does not cover.**

- An error from a check the watch does not see (a turn or message limit, or a direct cost or token check, such as a `TaskState` budget setter's) is held only where it reaches a holding site. An error agent code catches and drops is not held, a refusal after usage reached a limit exactly included. A bridged member's kept error is lost when the bridged agent is cancelled before its CLI exits (accepted, decision: Ransom, 2026-11-04), or when Inspect's bridge raises another error in its place ([Bridged generations](#bridged-generations)); how Inspect then records the sample is its own ([How errors reach the runner](#how-errors-reach-the-runner)).
- A limit reached exactly, with no later check that raises it and reaches the swarm, is not held.
- A nested swarm holds a sample limit it meets, and the outer swarm holds it too when its own watch sees it or one of its holding sites receives the inner swarm's re-raised error. Holding does not shield the inner swarm from the outer hard stop, which ends it as any outside cancellation does.

`tests/test_swarm_limits.py` and `tests/test_background_members.py` cover these cases; [Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) is the user-facing budget reference.

**What the swarm raises.** After the record, the ledger and the metrics are written, the swarm raises to its caller, in order of precedence: the cancellation or foreign error that ended it, as it arrived; else the first error it held, unchanged; else a failure of the exit accounting (writing the record, the ledger or the metrics, or filling the swarm's timeline). An accounting failure that is not the error raised becomes a note on it, so a held limit carries each such failure as a note ([docs/scoring.qmd](../docs/scoring.qmd)). A held limit that a foreign error or a cancellation outranks is not a note; the ledger's `ended_by` still names it. That precedence is the swarm's own. Who takes the raised error is Inspect's ownership ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)): a tool or handoff around the swarm that owns it consumes it, and what reaches the runner is classified by Inspect's rules ([How errors reach the runner](#how-errors-reach-the-runner)). Limits reached later in the stop are not in the raised error, and when the watch held first the raised error is the sample's limit alone, so other limits the same call reached are not in it either. Inspect's own limit nodes, such as a subagent's or a caller's, and a member's `SwarmTimeNode` emit their limit events when reached; the swarm's other node classes emit none, and the ledger keeps what they did (the members' statuses, `caps` and `overshoot`). The output the final step or the provisional answer set stays on the `AgentState`, which `as_solver()` copies to the task state ([Not this design](#not-this-design) has the one exception).

### The final step

After the members have stopped, the runtime leaves the cap nodes and runs the final step ([Final answer](swarm.md#controller-topology-termination-final-answer); [swarm-scoring.md The provisional answer and finalisation](swarm-scoring.md#the-provisional-answer-and-finalisation)) inside the final meter. It keeps these guarantees:

- **When it runs, and under which limits.** It runs unless a foreign error or an outside cancellation ended the swarm, whether or not a sample limit is held. The swarm's own caps no longer apply to it. The limits live in its context do: the sample's, with an enclosing message scope in place of the sample's message limit where one was entered, and every limit that encloses the swarm (a caller's `run()` limits, and for a nested swarm the outer swarm's caps and its member's lever and limits). An enclosing limit reached alone is foreign and propagates ([Exhaustion and errors](#exhaustion-and-errors)).
- **`provisional` says whether finalisation completed.** The runtime keeps a provisional answer current as members submit ([swarm-scoring.md](swarm-scoring.md#the-provisional-answer-and-finalisation)). Whatever ends the swarm before finalisation completes leaves the answer that was the output then, and the record's `provisional` is `true` exactly when finalisation did not complete. It does not say which answer is present.
- **A held limit ends it.** A sample-limit error that reaches the final step's catch is held and ends the step, so the record is `provisional: true` with whatever answer was the output at that moment.
- **Code that catches the error lets it complete.** Code in the final step that catches such an error itself, such as a verifier that turns a refused call into a failing verdict, lets finalisation complete with `provisional: false`; a limit the watch held is still raised.
- **An explicit cap gives a best-effort margin.** An explicit cap below what the sample has left, such as `Budget(cost=0.9 * R)` when `R` is left of the sample's cost limit at swarm start, leaves a model-calling final step headroom after a cost or token ending. The calls in flight when the cap stops the swarm spend from that margin first ([Overshoot and connection slots](#overshoot-and-connection-slots)). Whatever the budget, the final step's calls are checked against the live limits that apply to it (above), and those that find the sample's limit reached are refused and held.
- **Time.** The derived time cap holds back `reserve` (default 5%) of the sample's time limit, and grace is clipped to half the sample's remaining time, so that the stop and the final step have a chance to run before the sample's time limit cancels the swarm ([Stopping](#stopping)); cleanup the hard stop waits for, such as a bridged member's shielded proxy shutdown, can still take some of that time. `reserve` applies to the time cap alone.

[Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) is the user-facing account, including cache-answered and refused calls; `tests/test_final.py` and `tests/test_swarm_limits.py` cover these cases. The copy-out to the task state is checked against the sample's message limit again ([Not this design](#not-this-design)).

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
    stop_reason: str | None    # the swarm's first stop, closed set (see Stopping); None when no stop began; see Exhaustion and errors
    ended_by: str | None       # see Exhaustion and errors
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
- **Ord's grid (agent count × per-agent budget b).** Sweep `k` and `b` with `budget = k * b` and `split="equal"`; each member's share is `b` when nothing ran before the swarm, as in the example task. A derived cap is what the sample has left at swarm start, so after a setup solver that spent part of the limit each share is that remainder over `k`; label such a grid by the per-member share, the ledger's `caps` value divided by `k`.
- **Split as an ablation.** Hold `k` and `budget` fixed and sweep `split`. Pool and equal differ in whether one member can starve the others, which is a coordination effect worth measuring.

In every arm, analysis uses realized cost from the ledger and the sample, not the cap; the cap is recorded only as the condition.

### Interactions

**deepagent subagents.**
- Synchronous subagents run inside deepagent's `agent` tool, in the member's context, so the member's lever, share and limits meter them. A subagent's own `Subagent.limits` nest below, and its own limit errors come back to the member as a "Subagent stopped" result (`src/inspect_ai/agent/_deepagent/agent_tool.py:551-569`).
- A testing swarm cap (an explicit one, or a derived one in a scorer's swarm, [Deriving caps](#the-budget-parameter)), a share, the lever or a member token, cost or turn limit reached inside a subagent leaves deepagent's `agent` tool as Inspect's ownership and error selection deliver it, and so reaches the member wrapper; a member message limit, which the call owns, is mapped to a `limit` tool error by the same rules ([Limit errors inside tools](#limit-errors-inside-tools-and-handoffs)).
- Parallel-safe subagent calls run concurrently, so one deepagent member can hold several connection slots. The overshoot bound counts slots, not members, so it covers this.
- Background subagents stay rejected in M1 (swarm.md). M2 supports them through a private inspect_ai seam for where `background()` starts work and an owner per member in inspect_swarm (AI-5 and M2-5 in [swarm-implementation-plan.md](swarm-implementation-plan.md#m2-pull-requests); [swarm-background-members.md](swarm-background-members.md)). Children already inherit the member's context, so the lever stops them at their next call, and the drain awaits them through that owner. A child stopped by one of the member's nodes (its lever, share or limits) or by a testing swarm cap ends alone; its siblings and the member's agent continue, and the agent meets a reached shared node at its own next check.

**Bridged members.**
- Bridged generations are metered by the member's nodes. A limit error the bridge delivers to the member's agent is classified as a native member's is ([Exhaustion and errors](#exhaustion-and-errors), Classification); whether and when the bridge delivers it is Inspect's ([Bridged generations](#bridged-generations)). A testing cap begins the swarm's stop at its node either way, and a member cancelled by the hard stop before its CLI exits ends `cancelled`. A bridged member's background work is drained and stopped as any member's ([Stopping](#stopping), Background work), and a sample limit reached inside a bridged generation is held by [Sample limits are held](#sample-limits-are-held), which names the bridged cases it does not cover.
- **A later limit can lead.** A native member ends on its own limit at once. A bridged member's CLI can retry, or a request already in flight can finish, after the bridge has kept the member's own limit. When the bridge keeps and delivers another limit error entered before the member's limits (a testing cap, a share, the lever a stop closes, the sample's limit, a caller's limit), that limit leads the combined error ([Bridged generations](#bridged-generations)). The member then ends as Classification gives for that combined error, and an error that leaves the swarm is taken by whoever owns it ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)).
- A vendor swarm as one member (Codex multi-agent, Claude Code teams) is metered as one member: all its internal agents' generations go through its bridge. Its member limits are the vendor swarm's budget.
- A user-supplied bridged host tool that calls a model and reaches a swarm limit answers the CLI with a `limit` tool error; when the call does not own the limit, the bridge keeps it as for a generation ([Bridged generations](#bridged-generations)), and the member ends on it once the CLI exits. The swarm's own tools make no model calls.

**Bus channels (M2) and messages (later).** swarm-communication.md leaves to this design how limits treat its channels.
- Its storm controls (payload size, rate, inbox cap) are bus rules, not Inspect limits. They never raise `LimitExceededError` and never touch a swarm node.
- The swarm's communication tools make no model calls, so no swarm node is checked inside them, and a message costs its sender and its reader only the generations around the tool calls.
- **Waiting in `swarm_wait`** (M2, [swarm-wait.md](swarm-wait.md#time)) is wall-clock time inside a tool call. It counts towards the member's time limit, the swarm's time cap and the sample's time limit, as any tool call does. Inspect reports waiting time only for connection slots, model retries and pauses (`src/inspect_ai/_util/working.py:41-48`, its callers in `util/_concurrency.py:300` and `model/_model.py`), not for a tool blocked on an event, so the wait also counts as working time at a sample `working_limit`. This design keeps it so: a wait reported as sample waiting time would collapse with the other members' waits, as connection waits do ([Each limit kind](#each-limit-kind)), and member working limits are rejected anyway. The idle-time metric measures these waits separately ([swarm-wait.md Metrics](swarm-wait.md#metrics)).
- A stop releases every wait at once (step 0 of [Stopping](#stopping)), so a waiting member neither blocks the grace period nor needs the hard stop.

**Compaction.**
- Summary compaction is a generation: metered, counted as a turn, refused before dispatch once a node is reached. It checks the message limit against the summarisation input, which can trip a member's message limit one message early.
- Native compaction is metered by the lever and checks active token and cost limits before dispatch, so a soft stop refuses it before the provider call. Under `CompactionAuto`, a native compaction that trips a node is caught. Auto logs "Native compaction failed" and falls back to summary compaction, which is refused before dispatch, and the error reaches the member. That costs one misleading warning, not an extra call.
- Compaction thresholds are about context windows, not budgets. A member near its share still compacts when its context fills.

**Approvals and monitors.** Approval, review and in-process sentinel model calls run with token, cost, turn and working limits suspended (`suspend_limits()`). No limit of those kinds refuses or charges them: not a swarm cap, a soft-stop gate, a reached sample limit, or an error the bridge keeps. So one pending in a member during grace, in a verifier while members run, or in a bridged request already in flight still calls its model, bounded by grace and the hard stop, and one in the final step's verification is bounded only by outside cancellation (the sample's time or working limit, an enclosing deadline). Message and time limits still apply to them: a message limit reached on their conversation raises as any limit error does, and is classified by whichever message limit it is where it reaches a site ([Exhaustion and errors](#exhaustion-and-errors), Classification), held only when it is the sample's. Their tokens and cost remain in the sample's usage and are unattributed in the ledger. The bridge still refuses new bridged requests and host-tool calls once it keeps a limit.

**Nested swarms.** Which swarms hold a sample limit a nested swarm meets is in [Sample limits are held](#sample-limits-are-held).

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
- The reserve covers overshoot only on a best-effort basis (the loose connection-slot bound above), and whenever it fails, or under `derive=False`, a sample limit would cancel the other members at once, cutting off their in-flight calls and the final step. Holding the limit makes the stop orderly at the sample's own limit, so cost and tokens need no reserve.

**Enter no node for a derived cost or token cap.** The watch would still stop the swarm, but the derived number would need a second reporting path in `swarm_budget()`, the ledger's `caps` and `overshoot`, and shares. An untested node is cheaper.

**A derived cap that meters and tests itself at `L - u`, beside the watch.** Float rounding or a floored token formula can put it over before the sample's node, so the swarm would stop on `swarm_cap` a call below the sample's budget and return normally.

**Put the watch in the derived cap nodes.** It would cover only the default budget: under `derive=False` and explicit caps the stop would begin only where an error is held, so a dropped error could end the run normally with an exactly reached limit unrecorded. It would also give `swarm_cap` two meanings. The swarm meter is present under every budget, so one rule covers all of them.

**Hold the limit and return normally.** Later solvers would run, but their model calls would be refused by the same limit, and Inspect's exit check records a limit only when it is exceeded, so a limit reached exactly would leave the sample with no limit recorded. Re-raising ends a swarm arm the way it ends a single-agent arm.

**Skip the final step when a limit is held.** Simpler to state, but it would also drop final steps that make no model call, such as an artifact task's test suite in the sandbox. Running the final step and holding its refusals keeps them, at the cost of a refused call, which is free.

**Hold only token, cost and turn limits**, the kinds Inspect's guarantee covers. A sample message limit reached in a member's own conversation also reaches the runtime as an error, and holding it gives the other members the same orderly stop; leaving it out would need a rule of its own for one kind.

**Let a held limit outrank a foreign error.** The sample would always show its limit, but a crash during the stop would be hidden behind it. The swarm propagates the foreign error, so a crash is not replaced by the held limit; how the runner then records it, which can be by an earlier stopping leaf, is Inspect's classification ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)).

**Remove `reserve`, or default it to zero, or derive the time cap from `grace`.** Removing it or zeroing it leaves no planned headroom before the sample's deadline, which stays a separate hard stop, so the sample's cancel scope can cut the stop off as it begins, and removing it would make every logged `Budget` that names it fail validation on replay. Deriving the margin from `grace` ties two fields together and changes the time cap of every existing task.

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
- **No inspect_ai changes for limits.** M1's two inspect_ai prerequisites, the registry types (AI-1) and the tool-state scope (AI-2), come from swarm-api.md and swarm.md, not from this design ([swarm-implementation-plan.md](swarm-implementation-plan.md#inspect_ai)). Raising for bridged members relies on the bridge's limit routing ([Bridged generations](#bridged-generations)). Combined limit errors, limits leaving tool calls, and the bridge's kept limits ([Bridged generations](#bridged-generations)) need the inspect-ai release the package's `inspect-ai` dependency floor in `pyproject.toml` names. Holding sample limits relies only on what Inspect guarantees a runtime ([How errors reach the runner](#how-errors-reach-the-runner)). The two observability changes in [open question 2](#open-questions) (AI-3 and AI-4) are optional; the ledger's completeness rules relax as they land.
- **`swarm()` arguments in the log.** `Budget` and a member's limits are logged as their fields, by swarm-api.md's rule, so they are part of the task identifier and are rebuilt on replay ([The budget parameter](#the-budget-parameter)).
- **Statuses, stop reasons and the ledger's meaning.** Member statuses include `sample_limit:<type>` and stop reasons `sample_limit`, which the operator's agent list shows as it shows the others. The ledger's fields and version are those of every other run; `stop_reason`, `ended_by` and `interrupted` mean what [Exhaustion and errors](#exhaustion-and-errors) says, and logs written before sample limits were held read the same. Analysis passes statuses and reasons through as strings, and the log viewer has no enumeration of them. Analysis that finds budget endings by `swarm_cap` must also look for sample limits. The ledger's `ended_by` is evidence that a sample limit was involved, not proof of a hold ([Exhaustion and errors](#exhaustion-and-errors), On every exit path). Read it with `stop_reason`, `interrupted` and the sample's own recorded limit or error, which says what ended the sample ([Exhaustion and errors](#exhaustion-and-errors)).
- **Eval logs.** The ledger is an evidence event and a store entry, both versioned; the event type is [swarm-event-types.md](swarm-event-types.md)'s, and limits add none. Which swarm nodes write a `SampleLimitEvent` is [Swarm nodes](#swarm-nodes), Messages (only a member's `SwarmTimeNode`), so attribute a limit event by the member's status or the sample's outcome.
- **Checkpoint and resume.** On resume inspect_ai restores each member's history, transcript events and store and the sample's root limit nodes (`src/inspect_ai/util/_checkpoint/sample_runtime.py:147-225`), but not the swarm's bus and board state or its cap nodes. Members would remember a board that no longer exists, and swarm nodes would restart from zero, so a resumed swarm could overspend its cap. Resume is out of scope for swarms (swarm.md's [Not this design](swarm.md#not-this-design)), so a swarm refuses checkpointing: before any member runs, `SwarmRun.run()` raises `PrerequisiteError` if `sample_active().checkpointer` is not inspect_ai's no-op checkpointer, and the message says to turn checkpointing off for the task (decision: Ransom, 2026-10-29). It does not turn checkpointing off itself. The ledger keeps its `resumed` field and analysis its `swarm_resumed` column, so logs from versions before the refusal, which can have it true, read the same; a swarm that runs records `false`.

## Security

- **What reaches this code.** Model usage numbers and prices from providers, member names from the task's roster, and limit values from task parameters. Model output and tool arguments do not reach it; the ledger records numbers, statuses and model names, not content.
- **A member cannot raise its own budget.** Nodes, levers and shares live in the host process. A member's tools, including bridged tools and code in the sandbox, have no handle on them, and stop causes are set only by the runtime.
- **A held sample limit cannot be forged or used to extend the budget.** Holding recognises a sample limit by the identity of its node, which only Inspect creates; a model or a sandboxed tool cannot construct one, and agent code that raises its own `LimitExceededError` with no sample node in it is not held; the ordinary ownership rules decide what it ends (a sourceless `custom` stop ends only its member or background child). Holding grants no budget: a member that catches the limit gains nothing, since Inspect refuses the later dispatches the limit applies to while it stays reached, and the stop the hold begins closes the levers ([Stopping](#stopping)). A retune that raises the sample's limit lifts the sample's own refusal, but not the levers a stop has already closed, and it does not clear an error already held, which the swarm still raises ([Interactions](#interactions), Sample limit overrides).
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
- **Bridged members**, through a test agent that serves its generations through the bridge service's error forwarding and raises the limit the bridge kept once it exits, as `sandbox_agent_bridge()` does, so they run in portable CI (`tests/swarm_runtime.py`, `cli()`): a swarm cap, a share, a member limit and a soft stop give a native member's statuses, with no member cancelled and the call in flight at the soft stop completed and recorded; a bridged member's background work is drained as a native member's; a sample message limit it reaches ends the sample and is recorded in `ended_by`; with two overlapping generations, the first reaching a swarm cap and the second the sample's token limit, the sample limit ends the sample and is recorded in `ended_by`; and a CLI that compacts natively and retries twice after a swarm cap, a share, a member token limit or a member message limit makes no further compaction or generation; and under `Budget(derive=False)`, a call that reaches a member cost limit, an explicit cost cap, a cost share or a lever closed while it is in flight raises the sample's cost limit first and records it in `ended_by`, for native and bridged members alike, with a call below the sample's limit as a control; with derived caps, the call that reaches the cap and the sample's limit raises the sample's limit too; and a call that reaches an explicit cost cap and the sample's cost limit records one sample cost `SampleLimitEvent`, at the crossing (`tests/test_budget.py`); which stop comes first when one call reaches an explicit cap and the sample's limit is [Which reason](#sample-limits-are-held) (`tests/test_swarm_limits.py`). Three concurrent requests of a bridged member waiting for the model's one connection make one provider call when the first reaches the member's turn limit. When a retry finds a second limit reached after the member's first, the bridge keeps both, and the earlier entered leads: after a member cost limit, a token or cost cap gives `swarm_cap`; after a member token limit, the cost cap gives `swarm_cap`; a caller's token limit (holding the cost cap too) makes the member `errored` and is returned by the caller's `run()`, while the cap stops the swarm; and a sample token limit after a member cost limit ends the sample. A lever the controller closes after a kept member token error gives `stopped`, with cost metering suspended or not; the retry makes no call.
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

1. **Settled: caps derive from the sample's limits by default, and the sample's limits stop the swarm in order.** A swarm arm spends to the same cost or token limit as a single-agent arm, and when the swarm holds the sample's limit it stops in order and runs its final step ([Sample limits are held](#sample-limits-are-held); [The final step](#the-final-step)), so neither the ledger nor the comparison pays for the other. Only the time cap keeps a reserve, since the sample's time limit ends the swarm by cancellation ([The budget parameter](#the-budget-parameter); [Sample limits are held](#sample-limits-are-held); [Alternatives considered](#alternatives-considered)).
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
- **A warning for a model-calling final step under a derived budget.** A chain that ends with `synthesize` under derived cost or token caps usually does not synthesize when the run ends on its budget, since the final step's call finds the live remaining budget spent, unless a retune raised the limit or the model cache answers and the other checks permit it; the error the swarm held is raised either way. The swarm could warn at start; whether the warning would be noise for runs that usually end by submission is open.
- **An owner for callback background work.** Background work started by the controller, the verifier or the final step goes to the target it inherits: the sample's task group at top level, whose errors do not reach the runtime, and an outer member's owner when nested. No callback in the source, examples or satellites starts any ([swarm-background-members.md](swarm-background-members.md#not-this-design)).
