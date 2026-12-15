# Inspect Swarm: limits and budgets

## Overview

A swarm takes its budget the way a single agent does: from the sample's own limits. By default `swarm(budget=Budget())` reads the sample's cost, token and time limits when it starts. Its cost and token caps are what the sample has left of those limits, so a swarm arm can spend what a single-agent arm under the same limit can; its time cap holds back 5% of the sample's time limit (the reserve), so that during solving the swarm can stop and run its final step before the sample's time limit cancels it ([Deriving caps](#the-budget-parameter) has what differs for a scorer's swarm). Optionally, the budget can also be split into fixed shares per member, which makes the split an experimental condition to sweep. Each member may also have its own limits, as any agent run under `run()` does.

The swarm stops in order, through one procedure: a soft stop that closes the stop levers of running and idle members, a grace period, and a hard stop that cancels what is still running ([Stopping](#stopping) has what each step guarantees and its exceptions). Bridged members such as Claude Code are stopped the same way as native ones. When a running swarm holds the sample's own cost, token, turn or message limit and no foreign error or cancellation decides its ending, it stops in order, runs its final step, attempts its record and ledger, and then raises the limit to its caller ([Sample limits are held](#sample-limits-are-held) has when a limit is held and what takes precedence). A swarm whose derived cost or token cap is already spent when it starts is refused before any member runs ([The budget parameter](#the-budget-parameter)). The sample's time and working limits still end the swarm by cancellation, and which other errors escape it is [Exhaustion and errors](#exhaustion-and-errors).

After the members stop, the swarm writes a ledger of what was actually spent, per member and in total, which is what arms are compared on. It also states when its totals are only lower bounds: when calls were cancelled in flight, attempts failed, models had no prices, or native compaction may have run unobserved. All of this is inspect_swarm code over Inspect's existing limit trees, with no inspect_ai change.

## Where it lives

`Budget`, cap derivation and the start refusals, the split's shares, the swarm's node classes, meters and levers, the sample-limit watch (`MeterNodes.watch()`) and `swarm_budget()` are in [`_budget.py`](../src/inspect_swarm/_budget.py). The member wrapper, the re-created member limits (`member_nodes()`), statuses and the classification of an error where it leaves a member (`classify_errors()`, `group_refusal()`) are in [`_member.py`](../src/inspect_swarm/_member.py); the leaf tests it shares with the background owner (`owns()`, `take_held()`) are in [`_background.py`](../src/inspect_swarm/_background.py). The stop procedure, the runtime lever, holding (`SwarmRun._hold()`), the final step and the exit accounting (`SwarmRun.stop()`, `_supervise()`, `_account()`, `_exhaustion()`) are in [`_control.py`](../src/inspect_swarm/_controller/_control.py). The ledger's model, its event counting and its claims are in [`_ledger.py`](../src/inspect_swarm/_ledger.py), whose field docstrings are the ledger's reference.

The user docs are [Budgets](../docs/budget.qmd), [Members, Limits](../docs/members.qmd#limits) and [How a member ends](../docs/members.qmd#how-a-member-ends), and [Analysis, The ledger](../docs/analysis.qmd#the-ledger).

## Introduction

This is a deeper-dive design on one topic of [swarm.md](swarm.md), the high-level design: how Inspect's limits apply to a swarm and its members, how the swarm stops when its budget runs out, and how it records what was actually spent. It details swarm.md's [Limits and cost](swarm.md#limits-and-cost) and [Observer: accounting](swarm.md#observer-evidence-accounting-and-metrics), which link here.

It respects the decisions Ransom took on swarm.md (2026-10-07). Those that bear on this topic:
- inspect_ai limits stay soft, and nothing here depends on making them hard;
- inspect_ai internals may be used;
- Python 3.11+;
- members share the sample's sandbox by default.

It builds on the sibling designs and uses their terms:
- [swarm-api.md](swarm-api.md), the `swarm()` API: `Budget` is a field of `swarm()`, member limits and `bridged` are fields of the `Member` record, and every argument must log faithfully. A **controller** (a `@swarm_controller` object) decides who starts and when the swarm is done. The **runtime**, inspect_swarm's fixed code, owns member tasks, limits, stopping, finalisation and the ledger. Where swarm.md says "the controller" for these, it means the runtime.
- [swarm-scoring.md](swarm-scoring.md): the final-answer chain, the verifier the runtime calls on submissions, and `synthesize`, the one mode that makes a model call; the sample's usage includes the task's scorer calls.
- [swarm-communication.md](swarm-communication.md): the bus and its storm controls are not Inspect limits, and a stop closes the bus first.
- [swarm-background-members.md](swarm-background-members.md): each member's background work runs in an owner the swarm keeps for the member.

## Why

swarm.md settled the principles: a swarm-wide cap set the same way as a single agent's limit, caps as soft stopping rules, a realized-cost ledger for comparisons, an orderly stop with room for the final answer. The mechanics have to meet behaviour of Inspect's limits that those principles do not account for:

- **Working limits behave unlike token and cost.** A nested `working_limit()` is never checked, and how far the sample's working time advances while members wait depends on what the other members are doing at the time ([Each limit kind](#each-limit-kind)).
- **A cap's error does not always reach the member wrapper.** Background work ends alone on it when its owner contains it, and agent code can catch it, so the swarm's stop cannot wait for the wrapper to see it ([Stopping](#stopping), Triggers).
- **Cancelling members to stop them loses their in-flight usage.** A cancelled call records nothing, so the ledger can only mark it unknown.
- **Native compaction cannot be proved absent.** A model that can compact natively may have done so in a way the ledger cannot observe, so a total that includes such a model is a lower bound.

Each of these shapes what the swarm's budget code must do. The users who need it are the capability-scaling experiments (swarm.md's first user group): their comparisons rest on the cap being set the same way in every arm and on the ledger being right.

## Goals and non-goals

### Goals

- Define, for each Inspect limit kind (token, cost, turn, message, time, working), what it means for a swarm and for a member, and which the swarm accepts as a cap, a member limit or a split.
- One budget parameter whose default derives the swarm's cap from the sample's own limits, so a swarm arm and a single-agent arm differ only in the solver.
- A stopping procedure that keeps in-flight usage known where it can, bounds overshoot, and works the same for native and bridged members.
- An exhaustion policy: which errors the swarm recovers from, which it holds until it has stopped (the sample's own limits), which it propagates, and how.
- A final step that runs after every orderly stop, including one on the sample's limits, and a reserve of time for it before the sample's time limit.
- A ledger whose per-member figures cover everything a member's work spends, with stated coverage rules and claims.
- Budget splits (shared pool, equal shares, weights) as a sweepable task parameter.
- The interactions with deepagent subagents, background work, bridged members, compaction and the bus's channels, verified against the code.
- The nodes that meter model calls the runtime and a controller make, which swarm-api.md and swarm-scoring.md leave to this design.
- No inspect_ai changes for limits or the ledger.

### Non-goals

- Hard limits, or reserving budget for calls in flight (decision: Ransom, 2026-10-07).
- Per-member waiting-time and latency metrics. They belong to the metrics work ([Metrics](swarm.md#observer-evidence-accounting-and-metrics)); this design says only why a working limit cannot stand in for them.
- Reconciling against provider billing.
- Message and storm budgets on the bus (the communication deep dive), and per-member scores (the scoring deep dive).
- Checkpoint and resume of a swarm's budget state ([Not this design](#not-this-design)).

## What the swarm relies on from Inspect

Inspect documents its limits for users in [Setting Limits](https://inspect.aisi.org.uk/setting-limits.html), states what a runtime can rely on, and who owns a limit error, in its [limit-handling.md](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md), and accounts working time in [working-time-concurrency.md](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/working-time-concurrency.md). This section names only the properties of Inspect's limits the design builds on, and why each matters here; Inspect's own designs and code hold the rules. The suites under [Tests](#tests) cover these dependencies.

### Limit trees

- Each limit kind is a tree of nodes held in a `ContextVar`, and a task copies its context when it is spawned, so a node opened around a group of members meters all of them, and a task inherits the nodes of the context it starts from.
- Token, cost and turn usage is recorded on the leaf and every ancestor, and one check over the trees that are not suspended raises every exceeded node as one error (`LimitExceededError.limits`). A tree that is suspended is skipped, by recording and by checking alike.
- `run()`'s `apply_limits()` catches a limit error only when it owns every limit the error holds ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)), which is why the member wrapper classifies errors itself ([Exhaustion and errors](#exhaustion-and-errors)).
- `Limit` objects are single-use, which is why the swarm re-creates member limits per invocation ([What each kind does in a swarm](#what-each-kind-does-in-a-swarm)).
- A node's limit can change while it is open, as an operator's retune of the sample's limits changes it ([Interactions](#interactions), Sample limit overrides).

### Each limit kind

- **Token, cost and turn** limits count the calls below them, so a node above the members is swarm-wide. Token and cost limits are charged with the usage a call records; turn limits are charged one turn for each successful generation, a cache hit or a response without usage included, unless turns are suspended. A native compaction is checked against the active turn limits but adds no turn. A reached limit refuses later dispatches checked against its tree. While a cost limit with a value is active and cost is not suspended, Inspect refuses a call to a model with no cost data before dispatch, with `UnmeteredCallError`, which is not a limit error.
- **Message** limits check only the leaf, against the calling conversation's length, so they are per conversation: a member's own `message_limit` replaces the sample's for that member, and no node above the members is checked when they have their own.
- **Time** limits are a cancel scope: on expiry everything inside is cancelled, calls in flight included, and the error is raised where the limit was entered.
- **Working** limits are enforced only at the sample's root, by a monitor that ends the sample by cancellation; a `working_limit()` entered below the sample is never checked. How working time is counted while several tasks wait and work is Inspect's ([working-time-concurrency.md](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/working-time-concurrency.md)): a member's wait counts as waiting only while no known work overlaps it, so how far a sample working limit advances under a swarm depends on what the other members are doing. The swarm therefore rejects member working limits and warns when the sample has one ([The budget parameter](#the-budget-parameter)).

### Overshoot and connection slots

- A call takes a connection slot before the check that guards its provider dispatch, and a call waiting for a slot is checked there only once it holds one. So once a token or cost limit is reached, only calls already holding a slot can add to it. An earlier refusal, such as the sandbox bridge's at admission, before generation, cache lookup or a slot wait, only lowers that bound.
- So once a token or cost node's reached limit refuses new dispatches, the usage added while that threshold stays in effect is at most what the calls already holding a connection slot record. Their number is at most the model's configured maximum connections (the adaptive controller's maximum, not its current ceiling, since a resize can leave calls admitted under a higher ceiling running), which every sample shares, summed over the models of every context that charges the node: a swarm node's are the swarm's, while the sample's own nodes also charge work in the sample outside the swarm. This holds for token nodes, for the swarm's cost cap ([Swarm nodes](#swarm-nodes)) and for Inspect's cost nodes. During solving a derived cost or token cap only meters, so the threshold that refuses is the sample's live limit; what a retune does to it is [Interactions](#interactions), Sample limit overrides.
- Native compaction (`Model.compact()`) takes its slots from a separate pool per model and checks token and cost limits before each provider attempt, so compactions already dispatched add to the bound beyond the generation slots: count that pool separately.

### Limit errors inside tools and handoffs

- Inspect decides whether a limit error raised inside a tool call or handoff leaves it, by the call's ownership of its limits and its error selection among a tool stage's errors ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)). The swarm relies on two facts. When the error Inspect selects for a tool stage holds a limit the call does not own, it leaves the tool call and is raised in the calling agent, which can still catch it; Inspect can select another error of the stage instead.
- Background work started inside a tool is not the tool call's: it goes to the background target it inherits. Inside a member that is the member's background owner, which classifies its errors ([swarm-background-members.md How a task ends](swarm-background-members.md#how-a-task-ends)). Where no owner is set, as in the controller, the verifier or the final step of a top-level swarm, `background()` uses the sample's task group while that group is live, whose errors go to the runner, and refuses with `RuntimeError` once it has ended. An error that leaves a member's agent or its background work is classified where it leaves ([Exhaustion and errors](#exhaustion-and-errors), Classification).

### Bridged generations

- `sandbox_agent_bridge()` runs its model service inside the bridged agent, so bridged generations run in the member's context and are checked against its limit nodes. How the bridge answers the CLI's requests and host-tool calls, which limit errors it keeps and raises in the agent's own task once the CLI has exited, and when a cancellation or another error takes a kept error's place, is Inspect's ([limit-handling.md, The sandbox bridge](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#the-sandbox-bridge)).

### What the nodes record

- A call is priced, and its cost stored on its `ModelUsage`, before it is recorded, so a call that trips a token limit is recorded into cost nodes too, and the call's event carries its price.
- `ModelUsage.__add__` treats a missing cost as absent, so a sum that includes an unpriced call still has a number and cannot say whether it is complete.
- A response-cache hit adds no tokens or cost, so token and cost nodes count only newly incurred usage; but it adds a turn unless turns are suspended, and runs the limit check that follows a call before it returns, so a closed lever or an exceeded limit refuses it ([Swarm nodes](#swarm-nodes), The closed-lever rule).
- Approval, review and in-process sentinel model calls run under `suspend_limits()`; what that exempts them from, and how the ledger counts them, is [Interactions](#interactions), Approvals and monitors.
- Suspending one metering tree skips it: under `suspend_cost_limit()` a call's tokens are recorded and its cost reaches no cost node, and under `suspend_token_limit()` the reverse.
- Native compaction records usage through the same path. Each attempt admitted past its pre-dispatch check has a model event, opened at invocation and completed with its usage, error or cancellation; its origin is `compaction` unless an enclosing fixed origin, such as `scorer`, takes its place. A failure the provider billed (`CompactionNotApplied`, `CompactionResponseUnusable`) still records its usage, on its event and in the nodes. A native compaction is checked against active turn limits but adds no turn. Summary compaction is an ordinary generation, so it counts as a turn and checks the message limit against the summarisation input. `CompactionAuto` (deepagent's default) falls back to summary compaction when native compaction raises any exception, a limit error included.
- A call cancelled in flight records no tokens or cost and leaves an error event with no usage, and so does a native compaction cancelled in flight. A successful response whose provider reported no usage adds no tokens or cost either, though as a generation it adds a turn.

### How errors reach the runner

- AnyIO task groups raise an `ExceptionGroup` even for one failure; `collect()` unwraps a single one.
- During solving, the runner classifies what escapes a solver by Inspect's own rules, its exit check after the solvers included ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)); the runner's `TerminateSampleError` handler is where an `operator` limit is recorded, and a swarm cap error that escaped would be logged as a sample limit. What escapes a scorer's swarm after the solvers takes the runner's scoring error path instead, where it can be recorded as a sample error.
- What Inspect guarantees a runtime about the sample's limits its agents reach, delivery and later refusal included, is its runtime contract (the same section). The sample's time and working limits end the sample by cancellation.
- A scorer that runs after the solvers sees `sample_limits()` as snapshots (`_LimitData`), not live nodes, so none of its calls is checked against the sample's token, cost, turn or message limit. When the sample has a time limit, the runner opens a separate live scoring deadline, whose length is Inspect's (`_task_run_sample_attempt()` in `inspect_ai/_eval/task/run.py`), and that deadline cancels a scorer's swarm where it is; the swarm itself reads only the solving snapshot ([The budget parameter](#the-budget-parameter), A scorer's swarm). A scorer called during solving, through `score(state)`, sees the live nodes, and runs in its caller's context, under any swarm nodes that enclose it.
- **Copy-out.** `as_solver()` copies the agent's messages and then its output to the `TaskState` in a `finally`, after it has left the limits it applied, so the copy survives errors and cancellation. The message copy is checked against the message limit active where `as_solver()` runs: the sample's, unless an enclosing scope (a caller's `run()` limits, an outer solver's) replaced it. A wider enclosing limit lets a conversation through that the sample's would refuse; when the active limit refuses the messages, the output is not copied either, the task state keeps the previous solver's output, and that error replaces any the agent raised ([Not this design](#not-this-design)).
- Inspect checks at eval start that the task's model has cost data when the sample has a cost limit. Role models and models a member resolves for itself are not checked then; a call to one without cost data under an active cost limit raises `UnmeteredCallError` when it is made. The swarm's own check of its members' configured models is [The budget parameter](#the-budget-parameter), Cost data.

## Design

The sections below describe a swarm run during solving; what differs for a swarm a scorer runs after the solvers is listed under [Deriving caps](#the-budget-parameter).

### The node tree

The swarm opens its own nodes between the sample's and each member's:

```
sample limits (Inspect)       token · cost · turn · message · time · working
└─ swarm meter                meter, no limit: the swarm's total (ledger) and the
   │                          sample-limit watch
   ├─ swarm caps              cost and/or token node; only a testing cap starts a stop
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
- **cost and tokens:** the cap is what the sample has left, `L - u`; tokens are rounded down to a whole number and keep the sample node's metering `type`. A derived cost or token cap is entered as a cap node, so the ledger's `caps`, the split's shares and `swarm_budget()` use it as they use an explicit cap, but it tests nothing: it never raises and never begins a stop, which is the watch's ([Sample limits are held](#sample-limits-are-held), The watch); a second test that meters from zero would part from the sample's node by float rounding or a floored token formula and stop the swarm a call early.
- **time:** the cap is `L * (1 - reserve) - u`, in seconds from swarm start, enforced by the runtime's timer ([Stopping](#stopping), Triggers). The sample's time limit cancels the swarm where it is, which no runtime can hold, so the reserve is what gives the stop and the final step a chance to run before that deadline. Grace is not subtracted; instead every stop's grace is clipped when a sample time limit exists ([Stopping](#stopping)), so a short time limit does not fail at start for want of grace. A derived time cap of zero or less, when the time already used leaves nothing after the reserve, is refused (below).

**A scorer's swarm.** A swarm that a scorer runs after the solvers sees the sample's limits as snapshots that no call is checked against ([How errors reach the runner](#how-errors-reach-the-runner)). It differs from the rest of this design in these ways, which [Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) documents for users:

- it has no watch;
- its derived cost and token caps are testing caps, and a derived token cap counts all tokens, since a snapshot carries no metering type;
- its derived time cap, its start refusal and every stop's grace clipping read the solving time snapshot, not the scoring deadline the runner opens, which cancels the swarm where it is;
- what escapes it takes the runner's scoring error path ([How errors reach the runner](#how-errors-reach-the-runner)).

A **testing cap** is a cost or token cap node that tests itself: an explicit cost or token cap, or a derived one in a swarm a scorer runs after the solvers. Every other derived cost or token cap only meters. What a testing cap starts when its check raises is [Stopping](#stopping), Triggers; a time cap, explicit or derived, is the runtime's timer, which starts its own stop there.

**Refused at start.** A derived cost or token cap of zero or less, when the sample's limit is already reached, or a derived time cap of zero or less, when nothing is left after the reserve, refuses the swarm before it enters any node, starts any member or writes any record: with the sample's own limit error where a model call would find that limit, else with `ValueError` naming the limit and the usage already spent (`_refuse_reached()` and `_derived_time()` in `src/inspect_swarm/_budget.py`).

An explicit cap larger than what is left of a comparable sample limit (the same kind, and for tokens the same metering) is allowed, with a warning that the sample's limit can end the swarm first, logged only where that limit can end it (`_check_explicit()` in `src/inspect_swarm/_budget.py`).

Under `derive=False` nothing is derived: a cap left `None` is no cap, as it is under a sample without that limit, an explicit cap is checked and applied as above, and `reserve` has no effect. The sample's token, cost, turn and message limits are held as under the default budget ([Sample limits are held](#sample-limits-are-held)); its time and working limits cancel it. An explicit cost or token cap is a testing cap. A split with neither a cost nor a token cap is refused at start, as it is under a sample without those limits. A sample cost limit still needs cost data for every member's model (**Cost data** below), since Inspect refuses a call to an unpriced model under it.

This is what makes the cap a sample-level number: each arm reads its budget from the task's `cost_limit` and can spend to it, ending on that limit when a check raises it. The single-agent and swarm arms set `cost_limit=B`; Inspect applies the limit to each epoch, so the epochs arm sets `B / k` for `k` epochs ([swarm.md Eval questions](swarm.md#eval-questions-and-the-experimental-design-they-imply); [swarm-scoring.md Opting in](swarm-scoring.md#opting-in)). The other limit kinds a task can set do not derive caps:

- a sample **turn limit** already applies swarm-wide, because turns are recorded on every ancestor;
- a sample **message limit** applies to each member's conversation separately (leaf-only), unless a member's own message limit or an enclosing message scope is the active one ([Stopping](#stopping), Member wrapper and statuses);
- a sample **working limit** is accepted but is unreliable under a swarm ([Each limit kind](#each-limit-kind)), so the swarm logs a warning at start when one is set.

**Cost data.** When a cost cap applies, or under `derive=False` a sample cost limit, the swarm checks at start that every member's configured model has cost data (`_get_model_info_direct(model).cost`), mirroring Inspect's own check for the task's models, and raises `PrerequisiteError` otherwise. A model a member resolves at run time (a subagent's model, for example) cannot be checked in advance. While a swarm cost cap, cost share or member cost limit is active, Inspect refuses its calls with `UnmeteredCallError`, which is not a limit error. Under meters and levers alone, whose limit is `None`, its calls are counted as unpriced ([The ledger](#the-ledger)).

### Swarm nodes

The swarm never uses Inspect's own node classes for its stopping rules; it subclasses them. `SwarmTokenNode(_TokenLimit)` is the token-tree node and `SwarmCostNode(_CostLimit)` the cost-tree node. For re-created member limits there are also `SwarmTurnNode(_TurnLimit)` and `SwarmMessageNode(_MessageLimit)`. They override the methods that raise (`_check_self`, or `check` for the message node, which has no ancestors to check), and the token and cost nodes also override `record()`, to count unpriced calls and the cost recorded while token metering was suspended; `_budget.py` holds the classes. A member time limit is a `SwarmTimeNode(_TimeLimit)`, created fresh per invocation: it pauses while the member is held at a turn boundary ([swarm-turn-seam.md](swarm-turn-seam.md)) and is otherwise Inspect's time limit, raising where it was entered, in the member wrapper, not in the sandbox service.

**Cost is metered in the cost tree.** Every swarm node that limits or meters cost is a `SwarmCostNode`: the cost cap, each cost share, each re-created member cost limit, and the cost-tree node of each meter. Inspect records a call into the token and cost trees and then checks every tree that is not suspended in one pass ([Limit trees](#limit-trees)), so one check raises one error holding every testing limit it finds reached, listed by entry, the earliest first. A reached testing cost node refuses every later dispatch checked against it; a call made while cost metering is suspended (`suspend_cost_limit()`) skips the cost tree, that node included, and adds to no swarm cost node: no cost cap, share or member cost limit counts it, and the ledger leaves its cost unattributed. Which cap nodes test is the definition of a [testing cap](#the-budget-parameter); which error the runtime keeps when the watch has already held one is [Sample limits are held](#sample-limits-are-held). A `SwarmCostNode` also keeps the part of its cost recorded while token metering alone was suspended (`suspend_token_limit()`), for the ledger.

**Meters.** The swarm meter, each lever and the final meter are a `SwarmTokenNode` and a `SwarmCostNode` with no limits. The token-tree node meters tokens for the ledger and counts unpriced calls (`total_cost` is `None`); the cost-tree node meters cost. The token cap and token shares are single `SwarmTokenNode`s with a token limit. Unpriced calls add no cost and are counted separately (the ledger reports them). Under a swarm cost node with a limit, Inspect refuses them before dispatch; under meters and levers, whose limit is `None`, they run and are counted.

Swarm nodes differ from Inspect's in three more ways:

- **Ownership.** Each has an owner: the swarm, or one member. The runtime recognises its own errors by `source` identity against the nodes it created, split into *shared* nodes (swarm meter, caps, runtime lever, final meter) and *member-owned* nodes (that member's lever, shares and re-created limits). Which errors are the runtime's, which it holds and which are foreign is decided where an error leaves a member, its background work, the controller or the verifier ([Exhaustion and errors](#exhaustion-and-errors), Classification).
- **Cap stop.** How a [testing cap](#the-budget-parameter) starts the swarm's stop is [Stopping](#stopping), Triggers (`SwarmNode.exceeded()`).
- **Messages.** When exceeded they raise `LimitExceededError` as usual, with the kind's `type`, except the lever, which raises `type="custom"`. The message names the swarm and the reason ("Swarm cost cap reached", "Stopped by the swarm: verified"), except a member's `SwarmTimeNode`'s, which is Inspect's time-limit message. Apart from a member's `SwarmTimeNode`, which writes Inspect's time-limit event as Inspect's time limit does, when its scope catches the cancellation of its own deadline (a cleanup error raised after the deadline fired takes its place), they write no `SampleLimitEvent`, which the viewer would show as a sample limit; the runtime's ledger records the stop instead, in its store entry and evidence event ([The ledger](#the-ledger)).

The swarm meter also carries the watch on the sample's cost and token limits ([Sample limits are held](#sample-limits-are-held), The watch).

**Bridged members.** A node raises for a bridged member as for a native one, in the bridge's model service, so the nodes need not know which members are bridged. Whether and when the bridge delivers the error to the member's agent, or a cancellation takes its place, is Inspect's ([Bridged generations](#bridged-generations)); an error that reaches a site is classified as a native member's is ([Exhaustion and errors](#exhaustion-and-errors), Classification). The swarm still records which members are bridged:

- `member(agent_or_factory, bridged=None)` takes an explicit `bridged: bool | None`, a field of the `Member` record.
- With `None` (the default), the member counts as bridged when its agent's or factory's registry name is in the `inspect_swe/` namespace (`registry_info(...).name`, read from the record before any agent is built). That covers all of inspect_swe's agents, headless and interactive. Every other agent counts as native.
- The ledger records it, the metrics give a bridged member no tool-call run, since its CLI's tool calls leave no tool events, and `swarm()` refuses a bridged member beside a custom channel that has records ([swarm-communication.md Bridged members](swarm-communication.md#bridged-members)).

The wrapper sets a `current_member` `ContextVar` so the member's tools and `swarm_budget()` know which member they act for.

**The closed-lever rule.** A lever is a meter that never raises until the runtime closes it, with a reason: the soft stop closes the lever of every running or idle member and the runtime lever ([Stopping](#stopping)), the drain closes a member's at its end ([swarm-background-members.md The drain at member end](swarm-background-members.md#the-drain-at-member-end)), and an end request closes one member's ([swarm-turn-seam.md Ending a member from outside the chain](swarm-turn-seam.md#ending-a-member-from-outside-the-chain)); the first reason stays. Closing sets a stop gate on both of the lever's nodes:

- The cost-tree node's gate raises on every check of the cost tree that reaches it. The token-tree node's gate raises only while cost metering is suspended, when Inspect skips the cost tree, so one check raises the lever once.
- So a call checked against the closed lever is refused before dispatch, and a call in flight raises when it returns, after it is recorded, whatever the call's cost and whichever one of the two metering trees is suspended. A response-cache hit, which adds no tokens or cost and sends nothing, runs the same check before it returns, so the closed lever refuses it too.
- A call made with both suspended skips both nodes, so the closed lever cannot refuse it; the limits still active still apply to it. Suspending token and cost alone leaves turn limits active, while `suspend_limits()`, under which approval, review and in-process sentinel calls run, also suspends turn and working limits, leaving message and time limits.
- A nested model call in a tool call that meets the closed lever raises there, and whether that error leaves the tool call is Inspect's ([Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs)).

The lever's token-tree node's `ModelUsage` and its cost-tree node's cost are the member's meter for the ledger.

The sample's own nodes are untouched: the swarm reads them, through the watch and by the identity of the nodes in an error, but never changes them. Which sample limits the swarm holds, and so stops on, is [Sample limits are held](#sample-limits-are-held).

**Calls the runtime and the controller make.** The runtime calls the task's verifier on each submission while members run ([swarm-scoring.md Verdicts](swarm-scoring.md#verdicts)), and a controller may make model calls of its own. Both run under the *runtime lever*: a meter below the swarm caps, beside the members' levers. The runtime keeps these guarantees:

- **They count against the swarm's caps**, as members' calls do, and the ledger reports them as the swarm's (`runtime`), not any member's.
- **The levers stay siblings.** A task inherits the limit leaves of the context it is started from ([Limit trees](#limit-trees)), and a controller starts members from inside its own `run`. So the runtime saves a context inside the caps but outside the runtime lever, and starts every member from a copy of it, whenever the controller starts it: all at once, as `leaderless` does, or later, as a staged controller does. A member's call is charged to its own lever and never to the runtime lever, and the runtime lever is entered once per run (limits are single-use).
- **Verification runs in the runtime's task, not the member's.** A member's submission goes to the runtime's verifier task, which verifies submissions one at a time; a verifier call made in the member's task would be charged to the member's lever. When the member's `MemberEnded` is then queued is [Stopping](#stopping), The member's ending.
- **Cancelling the controller cancels no member.** The controller's `run` has a cancel scope of its own, and members live in a task group of their own, so step 0 of a stop cancels the controller and leaves the members to the soft stop and grace ([Stopping](#stopping)).
- The soft stop closes the runtime lever as it closes a member's, and the hard stop ends in-run verification. An in-run verification ends as the verifier's classification gives ([Exhaustion and errors](#exhaustion-and-errors), Classification); a submission it leaves unverified can be verified again inside the final meter ([swarm-scoring.md Verdicts](swarm-scoring.md#verdicts) says which).
- Errors from `run` and from verification are classified where they leave it ([Exhaustion and errors](#exhaustion-and-errors), Classification): the runtime lever is the controller's and the verifier's own node, and the controller's refusals raised because a stop had begun are removed as Classification says.

**Calls in the final step** run under the final meter, outside the caps ([The final step](#the-final-step)).

### What each kind does in a swarm

| Kind | Swarm cap | Member limit | Split | Notes |
|---|---|---|---|---|
| cost | yes (`Budget.cost`, a cost node) | yes | yes | Recommended for comparisons, and required when members use different models. |
| token | yes (`Budget.tokens`, any metering type) | yes | yes | For single-model swarms or unpriced models. |
| time | yes (`Budget.time`, a runtime timer) | yes | no | A member time limit cancels the member, so its in-flight calls are unknown. It cancels the member's agent only; its background children then get the drain's grace ([swarm-background-members.md](swarm-background-members.md#budget-member-limits-and-the-ledger)). |
| turn | no | yes | no | A sample turn limit is swarm-wide. |
| message | no | yes | no | Per conversation: a member without its own message limit is checked against the enclosing one, conversation by conversation. There is no pooled swarm-wide message cap. |
| working | no | rejected (`ValueError`) | no | Never enforced below the sample, and a sample working limit's progress depends on overlapping members' work. |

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

A member whose ending is decided by its share's error stops with the status `share` (which leaf decides is [Exhaustion and errors](#exhaustion-and-errors), Classification; a member that spends exactly its share and returns keeps its return's status), and its unused share is not given to others, so the split is a fixed experimental condition. A split with no capped kind is a `ValueError`. Shares nest under the swarm cap, so the cap still binds when shares add up to more than the cap because of overshoot; under a derived cap the sample's limit binds.

### Stopping

Every stop goes through one runtime method, `stop(reason)`. The first call wins: it records its reason and runs the procedure below, and later calls are no-ops. Reasons are a closed set: `all_done`, `submitted`, `verified`, `swarm_cap`, `swarm_time`, `sample_limit`, `quiescence` and `operator` ([swarm-operator-intervention.md](swarm-operator-intervention.md)). A controller may also return its own string, recorded as `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)).

The steps, in order (`SwarmRun.stop()` and `SwarmRun._supervise()` in `src/inspect_swarm/_controller/_control.py`; `tests/test_swarm_limits.py` covers them):

0. **Close, synchronously.** Before its first await, `stop()` marks the swarm as stopping, so no new member can be scheduled ([swarm-api.md Controllers](swarm-api.md#controllers) has what a controller then sees), and closes the bus, which releases every member waiting in `swarm_wait` ([swarm-wait.md](swarm-wait.md#when-a-wait-ends-without-news)). For a stop the controller did not request, it cancels the controller's `run`, which runs in a scope of its own and cancels no member.
1. **Soft stop.** It closes the levers of running and idle members (an idle persistent member's ending begins) and the runtime lever; a member already ending, after a refused hold, has its lever closed by its drain; a call then checked against a closed lever is refused ([Swarm nodes](#swarm-nodes), the lever). A member held at a turn boundary has its callback chain cancelled at once ([swarm-turn-seam.md](swarm-turn-seam.md)).
2. **Grace.** Wait until every started member has ended and every submission queued for verification is settled, or the effective grace has passed: `Budget.grace`, clipped when the sample has a time limit to half the time it has left when the stop begins, so the final step has a chance to run in the other half. Grace is a chance to finish, not a promise.
3. **Hard stop.** Request cancellation of every member whose agent or background work has not finished, and of in-run verification, and await their cleanup. What the ledger counts for the calls this cuts off is [The ledger](#the-ledger)'s.
4. **Finalise**, outside the caps ([The final step](#the-final-step)).

**Background work.** A member's `background()` work runs in an owner the swarm keeps for that member, which this procedure reaches unchanged ([swarm-background-members.md At the swarm's stop](swarm-background-members.md#at-the-swarms-stop)).

Why a soft stop:

- It keeps in-flight usage known: calls in flight at the stop complete and are recorded, where cancelling would leave each of them unknown.
- It bounds overshoot the same way a reached cap does, by the calls holding a connection slot ([Overshoot](#overshoot-and-connection-slots)), plus native compactions already dispatched in their own pool.
- It needs nothing from inspect_ai beyond subclassing its limit nodes ([Swarm nodes](#swarm-nodes), The closed-lever rule).

Grace bounds the wait before the hard stop requests cancellation, for members inside a long tool call (a test suite in the sandbox) as for any other. What runs after that request, shielded work and cleanup such as a bridged member's, whose bridge kills its proxy in a shielded scope (`inspect_ai/agent/_bridge/sandbox/bridge.py`), the hard stop waits for.

Triggers:

- **Testing caps** ([Deriving caps](#the-budget-parameter)) trip themselves. When a check of a testing cap raises, the cap node first calls `stop("swarm_cap")`, for a native or a bridged member and for the controller, so the stop begins even when the cap's error never reaches a site. Whoever receives the error ends as Classification gives ([Exhaustion and errors](#exhaustion-and-errors)); which stop comes first when the same check reaches the sample's limit is [Sample limits are held](#sample-limits-are-held), Which reason.
- **The sample's limits** stop the swarm when they are held ([Sample limits are held](#sample-limits-are-held), What holding does and The watch). A derived cost or token cap that is not a testing cap starts no stop of its own.
- **The time cap** is a timer task in the runtime's task group, not an Inspect `time_limit`. It calls `stop("swarm_time")`, so the time cap gets the same soft stop. The sample's own time limit stays a hard stop around everything.
- **The operator** can stop the swarm in order, as `stop("operator")` ([swarm-operator-intervention.md Stop](swarm-operator-intervention.md#stop)).
- **Controller stops.** A controller requests a stop by returning from its `run` with a reason: `submitted`, `all_done`, `verified` or `quiescence`, or a reason of its own, which the runtime records as `controller:<reason>` ([swarm-api.md](swarm-api.md#controllers)). [swarm-scoring.md When `leaderless` stops](swarm-scoring.md#when-leaderless-stops) says when the built-in `leaderless` returns each reason.

**Member wrapper and statuses.** The wrapper does not call `run()`. `run()` builds the member's `AgentState` from its input before it enters its limits (`run()` in `inspect_ai/agent/_run.py`), so the input and preamble would be checked against the active enclosing message limit, the sample's or a caller's, not the member's; and it copies the input into a state of its own, so when an error escapes it the caller loses the agent's output (swarm-scoring.md's [Terms](swarm-scoring.md#terms)). So the wrapper enters the member's nodes itself, then builds the member's conversation on the `AgentState` the runtime keeps for the member, as `as_solver()` keeps one, opens the member's agent span and calls the agent on that state. Entered first, a member message limit replaces the sample's for that conversation from its first message, above or below it; a member without one has its input checked against the message limit active where it runs, the sample's or an enclosing scope's. A member's limit error reaches the wrapper as Inspect delivers it through any tools and subagents between them ([Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs)), and the wrapper classifies an error that leaves the agent itself ([Exhaustion and errors](#exhaustion-and-errors), Classification). It enters a limit scope of its own (Inspect's `limit_scope_marker()`) around the member, so that the limits entered inside it, by its agent or its background work, record it. The wrapper is `run_member()` in `src/inspect_swarm/_member.py`.

**The member's ending.** Member statuses are a closed set: `submitted`, `unsubmitted`, `stopped`, `share`, `member_limit:<type>`, `swarm_cap`, `sample_limit:<type>`, `cancelled`, `errored`; swarm-api.md's `MemberHandle.status` and swarm-scoring.md's record use it unchanged. A member's status is what its agent's ending gave, unless its drain or its end changes it. `run_member()` and `output_status()` in `src/inspect_swarm/_member.py`, `unsupervised_error()` in `src/inspect_swarm/_seam.py` and `SwarmRun._end()` decide it, with its output ([swarm-scoring.md Terms](swarm-scoring.md#terms)); `tests/test_swarm_limits.py` and `tests/test_member.py` cover it, and [Members: How a member ends](../docs/members.qmd#how-a-member-ends) is the user table. The status and stop cause go into the member's evidence and the ledger, and its `MemberEnded` ([swarm-api.md Controllers](swarm-api.md#controllers)) is queued once its end is recorded and, if its submission was queued for verification, the queue has settled it; an error or cancellation that escapes the ending path or the queue before that point leaves its end recorded with no event. A supervised member that never reached a required turn boundary can end with its supervision error instead, for the endings that reach that check; which those are is the never-reached rule ([swarm-turn-seam.md Supported members](swarm-turn-seam.md#supported-members)).

**The wrapper with background work.** The wrapper enters the member's background owner around the member's nodes and drains it before the member ends when control reaches the drain; a foreign error or a cancellation that escapes first skips it ([swarm-background-members.md Entering the owner](swarm-background-members.md#entering-the-owner); [The drain at member end](swarm-background-members.md#the-drain-at-member-end)).

### Exhaustion and errors

The runtime runs members in its own task group inside the swarm nodes. It handles what ends a member, the controller, the verifier or the final step as follows; `SwarmRun` in `src/inspect_swarm/_controller/_control.py` holds the mechanics, and `tests/test_swarm_limits.py` covers each case.

**Classification.** Ownership is decided where an error leaves a member's agent, one of its background children, the controller or the verifier. The verifier's site is the verification of submissions and answers, in the run and in the final step's retry; the final artifact check (`final_verdict`) is not a site: it runs in the final step, whose catch holds a sample-limit leaf and lets everything else propagate ([The final step](#the-final-step)). Each of these sites splits the error into its leaves, a group's at any depth, and sorts each leaf (`take_held()` and `owns()` in `src/inspect_swarm/_background.py`, `classify_errors()` in `src/inspect_swarm/_member.py`):

- **Held:** a leaf that holds one of the sample's own limits, whatever else it holds ([Sample limits are held](#sample-limits-are-held)).
- **The site's own:** a leaf that is wholly the site's (`owns()`): its `source` is one of the swarm's caps or the site's own nodes (a member's lever, shares and re-created limits; the runtime lever for the controller and the verifier), and each limit it combines (`LimitExceededError.limits`) is one of them, a nested swarm's node (a swarm node entered inside the site's limit scope: the member's, or the swarm's for the controller and the verifier), or, at a member and its background work, a stop of itself. A *stop of itself* is a `LimitExceededError` with `type="custom"` and no `source`, which an agent raises to stop itself ([Members, How a member ends](../docs/members.qmd#how-a-member-ends)). An error holding only such stops, bare or grouped, ends the member `member_limit:custom` when it leaves the member's agent (subject to the never-reached rule in [Stopping](#stopping), The member's ending), and ends only the child when it leaves a background child; combined with the member's own limits, it leaves the status to them. The controller and the verifier never count it as theirs.
- **Foreign:** every other leaf: a crash, `TerminateSampleError`, or a limit error that holds any other limit (one agent code entered itself, a caller's, an outer swarm's), which makes the whole leaf foreign, so that it propagates toward that limit's owner (at a member, subject to the never-reached rule in [Stopping](#stopping), The member's ending).

The held leaves are held and the site's own are removed. What is left, the foreign leaves and any cancellation trio grouped with them, is raised. The controller also removes the `start()`, `wake()` and callback refusals raised because a stop had begun, so a controller whose error is only such refusals, bare or in an `ExceptionGroup`, ends with the stop. The site then ends:

- **Nothing left to raise.** The site ends as on its own limit. A member's agent ends `sample_limit:<type>` when a leaf was held ([Sample limits are held](#sample-limits-are-held), Attribution); else `swarm_cap` when a cap's leaf was among its own; else with the status its first own leaf gives, such as `share`, `stopped` or `member_limit:<type>`. The member's published status, which can differ (a persistent member stopped while it still holds its answer ends `submitted`), and whether it drains, then follow the member-ending rule ([Stopping](#stopping), Member wrapper and statuses). A background child ends alone: the owner cancels nothing else for it, though a stop its limit began (a held limit, a testing cap) reaches its siblings and the member's agent as any stop does. The controller's `run` ends. An in-run verification leaves its submission unverified; in the final step's retry, a held limit ends finalisation ([The final step](#the-final-step)).
- **Something left to raise.** It propagates. The controller's own cancel scope absorbs the stop's cancellation of it, so only what is left beyond that cancellation leaves the controller. A member raises it without draining; what it raises and its status are the member-ending rule's ([Stopping](#stopping), Member wrapper and statuses). From a background child, a remaining foreign failure cancels the member's agent and the other children and leaves the owner, where the member wrapper treats it as foreign; a remainder that is only a cancellation is counted and re-raised as the child's cancellation, into the owner's AnyIO task group (`MemberBackground._run()` in `src/inspect_swarm/_background.py`). A held leaf beside it is still held, so the swarm's stop has begun, but the held limit does not decide how the site ends.

An unsupported group, a task-built `BaseExceptionGroup` that is not an `ExceptionGroup`, that reaches `group_refusal()` in `src/inspect_swarm/_member.py` is refused with `TypeError`; the member wrapper, the controller and the submission verifier call it, and an artifact task's final verification holds the group's limits without that refusal (decision: Ransom, 2026-12-11).

**Foreign errors** propagate from the site that classified them (Classification, above). One raised while members run ends the runtime's task groups, which cancel the other members, cutting off their calls as [The ledger](#the-ledger) accounts, and the final step does not run. One raised in the final step, such as a verifier's, ends finalisation, with the record `provisional` ([The final step](#the-final-step)).

**Cancellation from outside** (the sample's time or working limit, an operator interrupt) arrives as a cancellation. It prevents grace and the final step when it arrives before them, and ends either one it arrives during; the runtime still awaits the members' own cleanup, such as shielded reaping under users isolation. When a cancellation ends the final step, the record is `provisional`.

**On every exit path** of a swarm that started, past the checks it makes at start, the runtime attempts the record, ledger and metrics writes in a synchronous `finally` ([swarm-result-record.md](swarm-result-record.md#when-it-is-written) has which write depends on which) (the output was already set on the `AgentState` as submissions and verdicts arrived, or when finalisation settled the answer); a swarm refused at start writes none of them. Transcript events and store writes are synchronous (`transcript()._event()`, which `transcript().info()` also calls), so they run even during cancellation. How the ledger records the way the swarm ended (`stop_reason`, `ended_by`, `interrupted`, `final_cancelled`) is [How the ledger records the ending](#how-the-ledger-records-the-ending).

Member limits are not exhaustion. The wrapper records them as statuses, and the member's siblings continue.

The runtime keeps the swarm's own `AgentState.messages` to the task input plus the final assistant message. Member conversations live in their spans, the lanes of the swarm's timeline. A concatenation of members' conversations would be checked against the message limit active when `as_solver()` copies it ([How errors reach the runner](#how-errors-reach-the-runner), Copy-out).

### Sample limits are held

A *sample limit* is one of the sample's own token, cost, turn and message nodes, the roots `sample_limits()` returns, recognised by identity. A limit error is held when any of its limits is a sample limit, whatever else it holds: the swarm's caps, shares, levers and member limits, a nested swarm's nodes, a limit agent code entered (a member's `run(child, limits=[...])`, a deepagent subagent's), or a limit entered outside the swarm (a caller's `run(swarm(...), limits=[...])` limit, an outer swarm's cap). Holding adds the orderly stop and changes nothing about who owns the error: Inspect's ownership and error-selection rules ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)) decide whether an error reaches a holding site at all, inside the swarm, and who takes it once the swarm raises it again, outside it, a tool or handoff between a nested swarm and its outer swarm included. The rules below apply to the errors that reach a holding site and to the limits the watch sees.

**Where.** Every site that classifies an error holds ([Exhaustion and errors](#exhaustion-and-errors), Classification): the member wrapper, the member's background owner, the controller and the verifier, in the run and in the final step's retry. So do the result contract's `answer_key` (a sample-limit error that escapes the key is held and leaves the answer with no key) and a catch around the whole final step, which take the held leaves out and raise the rest. The first error held is kept unchanged (What holding does, below).

**What holding does**, synchronously: the runtime keeps the error if it is the first held, and calls `stop("sample_limit")`, which, as every `stop()`, does nothing once a stop has begun. How the site then ends is Classification's ([Exhaustion and errors](#exhaustion-and-errors), Classification). A held error never fails the swarm by itself. An error the watch has held and a site holds again is harmless.

**The watch.** Under every budget, on every model-call check on which the swarm finds the sample's cost or token limit reached, it holds the limit as What holding does says, even if the error then reaches no holding site. `MeterNodes.watch()` in `src/inspect_swarm/_budget.py` installs it, and `tests/test_swarm_limits.py` and `tests/test_budget.py` cover it.

**Which reason.** When the same check, before any stop has begun, raises both a testing cap and a sample limit the watch sees, either stop can come first, so `stop_reason` can be `swarm_cap` or `sample_limit`; for a sample limit the watch does not see, the cap's stop comes first. Errors from different checks, such as one member's call that reaches a testing cap while another member's error holding an unwatched sample limit reaches a holding site, race: whichever stop begins first sets the reason. A stop that began earlier, for any reason, keeps its reason when a later call, in grace or the final step, is the first held.

**Attribution.** `sample_limit:<type>` takes the top-level `type` of a held error, with no promise about the order of the limits inside it: a member's status ([Exhaustion and errors](#exhaustion-and-errors), Classification) that of the error that ended the member, the ledger's `ended_by` that of the error the runtime kept, so the two can differ.

**What holding does not cover.**

- An error from a check the watch does not see is held only where it reaches a holding site, so such an error that agent code catches and drops is not held, a refusal after usage reached a limit exactly included. A bridged member's kept error that the watch did not see is held only once Inspect's bridge delivers it to the member's agent and it reaches a holding site; whether it is delivered, or a cancellation or another error takes its place, is Inspect's ([Bridged generations](#bridged-generations)), and losing it to a cancellation before the CLI exits is accepted (decision: Ransom, 2026-11-04).
- A token, cost or turn limit that a check let usage reach exactly is held only through a later check that raises it, when the watch sees that check or its error reaches a holding site.
- Nested swarms apply this rule independently at each level: each swarm, inner or outer, holds a sample limit when its own watch sees the check or the error reaches one of its holding sites. Holding does not shield the inner swarm from the outer hard stop, which ends it as any outside cancellation does.

`tests/test_swarm_limits.py`, `tests/test_budget.py` and `tests/test_background_members.py` cover these cases; [Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) is the user-facing budget reference.

**What the swarm raises.** After the record, ledger and metrics writes have been attempted, the swarm raises to its caller, in order of precedence: the cancellation or foreign error that ended it, as classification left it (its group shape is not promised); else the first error it held, unchanged; else a failure of the exit accounting (writing the record, the ledger or the metrics, or filling the swarm's timeline). Each accounting failure that is not the error raised becomes a note on the error raised ([docs/scoring.qmd](../docs/scoring.qmd)). A held limit that a foreign error or a cancellation outranks is not a note; the ledger's `ended_by` still names it. That precedence is the swarm's own. Who takes the raised error, a tool or handoff around the swarm included, is Inspect's ownership and error selection ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)), and what reaches the runner is classified by Inspect's rules ([How errors reach the runner](#how-errors-reach-the-runner)). A held error that is raised is the one first held; a limit only a later check reached is not in it. The output the final step or the provisional answer set stays on the `AgentState`, which `as_solver()` copies to the task state ([How errors reach the runner](#how-errors-reach-the-runner), Copy-out).

### The final step

After the members have stopped, the runtime leaves the cap nodes and runs the final step ([Final answer](swarm.md#controller-topology-termination-final-answer); [swarm-scoring.md The provisional answer and finalisation](swarm-scoring.md#the-provisional-answer-and-finalisation)) inside the final meter. It keeps these guarantees:

- **When it runs, and under which limits.** It runs unless a foreign error or an outside cancellation ended the swarm, whether or not a sample limit is held. The swarm's own caps no longer apply to it. The limits Inspect enforces in its context do: the sample's and those that enclose the swarm (a caller's `run()` limits, and for a nested swarm the outer swarm's caps and its member's lever and limits), except that the final conversation is checked only against the active message limit, an enclosing message scope's where one was entered, else the sample's. An error holding an enclosing limit and no sample limit that leaves the final step's code is foreign and ends finalisation ([Exhaustion and errors](#exhaustion-and-errors), Foreign errors).
- **`provisional` says whether finalisation completed.** The runtime keeps a provisional answer current as members submit ([swarm-scoring.md](swarm-scoring.md#the-provisional-answer-and-finalisation)). The record's `provisional` is `true` exactly when finalisation did not complete. It does not say which answer is present: the record saves the selection the answer rule makes at exit from the members' results and any synthesis result, while the `AgentState` keeps the output last set on it, and the two can differ when finalisation did not complete.
- **A held limit ends it.** A sample-limit error held in the final step, by the verifier's retry or the catch around the step ([Sample limits are held](#sample-limits-are-held), Where), ends the step, so the record is `provisional: true`.
- **Code that catches the error can return.** Code in the final step that catches such an error itself, such as a verifier that turns a refused call into a failing verdict, returns normally, and finalisation continues under the remaining checks; it completes, with `provisional: false`, only if no later step ends it. A limit the watch held is still raised by the usual precedence ([Sample limits are held](#sample-limits-are-held), What the swarm raises).
- **An explicit cap gives a best-effort margin.** An explicit cap below what the sample has left of a limit that measures the same usage (a cost cap under the sample's cost limit, a token cap under a token limit of the same metering type), such as `Budget(cost=0.9 * R)` when `R` is left of the sample's cost limit at swarm start, leaves a model-calling final step headroom after a cost or token ending, for usage that adds the same amount to both (a token formula that depends on prior spend can add different amounts to the sample's node and to a fresh cap). The call that trips the cap and the calls in flight when it stops the swarm spend from that margin first ([Overshoot and connection slots](#overshoot-and-connection-slots)).

[Budgets: The sample's limits](../docs/budget.qmd#the-samples-limits) is the user-facing account, including cache-answered and refused calls; `tests/test_final.py` and `tests/test_swarm_limits.py` cover these cases. The copy-out to the task state is [How errors reach the runner](#how-errors-reach-the-runner)'s.

### The ledger

The ledger is what analysis compares across arms (swarm.md: "caps are stopping rules; comparisons use realized cost"). It is written once, in the runtime's `finally`, as an evidence event of kind `ledger` ([swarm-event-types.md](swarm-event-types.md#how-inspect_swarm-writes-them) defines its format) and in the sample's store under `inspect_swarm:ledger`. Both hold the same JSON dump of `SwarmLedger`, so the store entry is a dictionary; `swarm_ledger()` in `inspect_swarm.analysis` reads it from a sample and validates it into a `SwarmLedger`. The model, with a `MemberLedger` per member in roster order and `Meter` and `Calls` for each meter and call count, is in [`_ledger.py`](../src/inspect_swarm/_ledger.py); each field's docstring is its definition, and [Analysis, The ledger](../docs/analysis.qmd#the-ledger) gives users the same account with an example. The fields that say how the swarm ended have their rules in [How the ledger records the ending](#how-the-ledger-records-the-ending), below. This section says where the figures come from and what the ledger claims about them.

Sources and coverage:

- **Per-member usage comes from the member's lever**, not from summing model events. The lever meters every call made in the member's context while the lever's tree is active: the member's own generations, its synchronous subagents and any tool that calls a model (a `score(state)` call included), summary and native compaction, bridged generations, and its background work ([swarm-background-members.md Budget, member limits and the ledger](swarm-background-members.md#budget-member-limits-and-the-ledger)). Each of the lever's two nodes misses what its own tree did not record: a call made under `suspend_token_limit()` has its cost metered and its tokens not, one under `suspend_cost_limit()` its tokens and not its cost, and approval, review and in-process sentinel calls, which run under `suspend_limits()`, neither. Cache replays and calls with no usage record nothing.
- **The runtime's and the final step's usage** come from the runtime lever ([Swarm nodes](#swarm-nodes), Calls the runtime and the controller make) and the final meter, and **the swarm's** from the swarm meter, which records every call in the swarm's context, on the same per-tree terms: the members, the runtime, the final step and anything else started there. An intermediate `score(state)` call made inside the swarm during solving runs under the swarm's nodes like any other call in its context, so its usage is in the meter of the context that made it and in the swarm's figures.
- **Call counts come from the events the ledger observes.** The ledger counts the `ModelEvent`s the transcript delivers to it during the interval whose span ancestry includes the swarm's agent span: member spans, the final step, the runtime's calls, and any other call in the swarm's span. Per-member counts use the member's spans. An event counts whether or not a meter recorded its usage, so a suspended call is counted while its usage stays unattributed. An event the transcript does not deliver, such as one an enclosing sink retains, is not counted, so a meter can record usage for a call the counts miss.
  - **Pricing is per call.** Each completed event carries its call's price, so the counts show unpriced calls that no aggregate can, such as a router or fallback that prices one serving model and not another (`ModelUsage.__add__` keeps the known cost), or calls no meter sees. The swarm meter's own count of unpriced calls (`unpriced_calls_recorded`) and `unpriced_models` (models whose sample delta has tokens but no cost) are cross-checks.
  - **Errored attempts.** `errored` counts every observed non-cache attempt whose event ended with an error or was still pending when the swarm had drained, whether or not a retry later succeeded, and the requests a provider's client retried inside one call (the event's `retries`), since an event keeps only its last request's usage. The event keeps an error string, not a status code, so the ledger cannot tell a request the provider rejected before inference from one it ran and billed, and counts every errored attempt as possible unknown spend, rate-limit rejections included. That holds even when the event does carry usage, as a native compaction failure the provider billed does: its usage is recorded, and the attempt still clears completeness. A refusal at a limit check made before the attempt's event opens leaves no event and is not counted; a call refused by a later check, after its event opened (a generation that waited and was checked again before dispatch), is counted, though no request was sent. `no_usage` counts events completed with output but no usage.
  - **Cache replays** (`cache="read"`) are counted and excluded from the pricing and usage checks.
- **Native compaction is judged by capability.** Native compactions have model events, which the ledger counts as calls. Completeness is still judged by capability, which is conservative: nothing observable proves that no code compacted natively without the ledger seeing it, and the driver's `CompactionEvent` and strategy names prove nothing about what a strategy called. So the ledger collects, through Inspect's `collect_model_events()` opened in the swarm's context, the model of every completed interaction started there, native compactions included, whatever sink its event went to, and lists in `native_compaction_classes` each such model's `ModelAPI` class that overrides `compact()`, as OpenAI's and Anthropic's do. A nonempty list makes the total a lower bound, whether or not any compaction happened. A class that is only loaded does not count, since importing a provider loads its class whatever model runs. The claim's stated limit, as the filesystem observation limit is for communication ([swarm.md Security](swarm.md#security)), is a native compaction in a task that does not inherit the swarm's context; a call still in flight at the end is not collected, but when its event was observed it counts as errored, which already clears `total_complete`.
- **The sample delta** is the sample's model usage at the end minus at the start. `unattributed` is what it holds beyond the swarm meter: the tokens and cost of calls made under `suspend_limits()` (approval, review and in-process sentinel calls), the tokens of calls made while token metering alone was suspended, the cost of calls made while cost metering alone was suspended, plus anything that ran in the sample during the swarm outside its contexts.
- **Totals per arm** stay as swarm.md set them: Inspect's sample `model_usage`, which every arm has. It includes the task's scorer calls, because it is read after scoring; the comparison accepts that, since every arm is graded by the same scorers (decision: Ransom, 2026-10-08). Each ledger is written when its swarm returns and covers that swarm's run: a solver's swarm returns before scoring, so its figures (the meters and `sample_delta`) cover the solve only, and a scorer's swarm writes the ledger of its own run during scoring. When swarm-scoring.md's deferred cost boundary is built, arm totals move to its `solve_usage` ([swarm-scoring.md](swarm-scoring.md#the-cost-boundary-deferred)). The ledger reconciles with the sample's usage over its own interval: `unattributed` must not be negative in tokens, nor in cost beyond a small tolerance relative to the cumulative cost of the models used, which absorbs the rounding a difference of cumulative sums carries and the different summation order of the sample (per model) and the meters (per call). A negative remainder would mean the swarm counted a call twice, so the ledger logs an error.
- **`caps` and `overshoot`.** `caps` holds each cap as entered at swarm start, derived or explicit, and the time cap in seconds. `overshoot` compares, per capped kind, the cap node's own usage at the end (the members' and the runtime's calls under the caps, the token cap by its metering type; not the final step, which runs outside them) or, for time, the time elapsed since the swarm started, with that cap, and lists the kinds that went past it. It does not compare total spend: the swarm meter's total also holds the final step.

Claims. Completeness is judged over the whole interval the ledger covers (members, the runtime lever, the final step and any other call in the swarm's span), and is conservative where calls cannot be observed:

- `total_complete` requires all of:
  - no agent loop was cancelled: no member `cancelled`, no member with `background_cancelled` above zero, no `interrupted`, no `final_cancelled`. A cancelled loop may have had a native compaction in flight that left no trace.
  - in the swarm-wide `calls`: zero `errored`, zero `no_usage` and zero `unpriced`;
  - zero `unpriced_calls_recorded`, and `unpriced_models` empty;
  - `native_compaction_classes` empty.

  Otherwise the arm's total is a lower bound, reported with the counts that cleared the flag. The swarm's columns for `samples_df()` carry `errored`, `no_usage`, `unpriced` and the unpriced models; the other reasons (cancelled members, `interrupted`, `final_cancelled`, `unpriced_calls_recorded`, native compaction classes) stay in the ledger (decision: Ransom, 2026-10-20). Usage a call left unknown is unknown to the sample's `model_usage` too, so the flag applies to the arm's total, not only to the swarm's figures. It judges the run that wrote the ledger: for a solver's swarm, the solve, so the task's scorer calls, which the sample total also includes, run after the ledger is written and are not in it. The `swarm_complete` column of `samples_df()` adds a check of the finished sample: it is false when the sample's `model_usage` has a model with tokens and no cost, so a scorer's unpriced calls clear it even when the ledger's `total_complete` is true.
- **The compaction rule is strict for the models the swarm uses.** Any run whose swarm used an OpenAI or Anthropic model, or a custom provider with native compaction, reports a lower-bound total, whichever compaction strategy its members chose. Complete totals are possible only when the swarm uses no native-compaction provider ([Not this design](#not-this-design) has the per-call judgement that would relax this).
- `attribution_complete`: `total_complete`, and `unattributed` has zero tokens and its cost is within the tolerance of zero. Otherwise per-member figures are lower bounds, and the arm's total is unaffected. Usage made with a metering tree suspended counts here only through that residual: a suspended call that adds no tokens and no cost outside the tolerance, such as a cache replay or a zero-price call under cost suspension, leaves attribution complete.

### How the ledger records the ending

Four fields say how the swarm ended; [Analysis, The ledger](../docs/analysis.qmd#the-ledger) defines them for users, and `_account()` and `_exhaustion()` in `src/inspect_swarm/_controller/_control.py` hold the rules:

- **`stop_reason`** is the reason of the swarm's own stop, the first `stop()` ([Stopping](#stopping)), and `None` when no stop began. An `operator` stop is the one exception: the ledger writes `None` in its place when the run is known to fail or be cancelled when the ledger is written, since an operator's stop can reach a run as it tears down ([swarm-operator-intervention.md The stop guard](swarm-operator-intervention.md#the-stop-guard) owns the rule and its limit).
- **`ended_by`** says what ended the swarm from outside, best effort, from direct evidence only:
  - when a sample limit was held, `sample_limit:<type>` of the first error held, however the run then ended ([Sample limits are held](#sample-limits-are-held), Attribution);
  - else, when an outside cancellation ended the run, alone or escaping the final step together with a failure, the cause the sample shows: `operator` for an interrupt, `sample_limit:<type>` for a limit the sample has recorded or its time limit reached, and `unknown` when the sample shows none. A scorer's swarm checks time against the solving snapshot ([The budget parameter](#the-budget-parameter), A scorer's swarm), so a cancellation by the live scoring deadline can leave `unknown`;
  - else, when a foreign error ended it, `unknown` while the sample shows an outside cause, since which came first is not known, and `None` otherwise;
  - `None` for a run that was not interrupted.

  So `unknown` can remain where the cause was outside the swarm but nothing in the sample names it. The runtime does not read exception contexts or compare deadlines to order a crash and a cancellation; better attribution, if needed, belongs in Inspect.
- **`interrupted`** is set when a foreign error or a cancellation ended the swarm, in the run or in the final step. A held limit does not set it, even when it ended the final step.
- **`final_cancelled`** is set when the final step had begun and a cancellation alone ended it.

Whether the swarm stopped in order is read from `interrupted` and the members' statuses.

### Budget splits as a sweep axis

Agent count, budget and split are task parameters. The task sets each arm's sample limit, `B` per sample or `B / k` per epoch for an epochs arm ([The budget parameter](#the-budget-parameter)), and the swarm derives its cap from it, so every arm can spend the same budget, and a swarm arm's budget ending, when the swarm holds the sample's limit and raises it ([Sample limits are held](#sample-limits-are-held), What the swarm raises), is that limit, raised as a single agent's is; [Budgets: Sweeps](https://meridianlabs-ai.github.io/inspect_swarm/budget.html#sweeps) has the example task.

swarm-api.md's version of this task passes the cap explicitly, `Budget(cost=cost)`, with no sample limit; both work. Deriving it from `cost_limit` is what lets every arm read its budget from the same task setting. Because `Budget` is a pydantic model, arms that differ only in `split` are distinct in an eval set ([The budget parameter](#the-budget-parameter)).

- **Matched cap (swarm.md's first question).** Sweep `k` at a fixed `budget`, with `split="pool"`. A run with `k=1` is the single-agent arm with the same accounting.
- **Ord's grid (agent count × per-agent budget b).** Sweep `k` and `b` with `budget = k * b` and `split="equal"`; each member's share is `b` when nothing ran before the swarm, as in the example task. A derived cap is what the sample has left at swarm start, so after a setup solver that spent part of the limit each share is that remainder over `k`; label such a grid by the per-member share, the ledger's `caps` value divided by `k`.
- **Split as an ablation.** Hold `k` and `budget` fixed and sweep `split`. Pool and equal differ in whether one member can starve the others, which is a coordination effect worth measuring.

In every arm, analysis uses realized cost from the ledger and the sample, not the cap; the cap is recorded only as the condition.

### Interactions

**Subagents and bridged members.** Synchronous deepagent subagents, a member's background children ([swarm-background-members.md](swarm-background-members.md)) and bridged generations, a user-supplied bridged host tool's included, run in the member's context, so the member's nodes meter them. Which limit error then reaches the member's agent, and when, is Inspect's ([Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs); [Bridged generations](#bridged-generations)); an error that reaches a site is classified there ([Exhaustion and errors](#exhaustion-and-errors), Classification). Parallel subagent calls let one member hold several connection slots, which the overshoot bound counts ([Overshoot and connection slots](#overshoot-and-connection-slots)). A vendor swarm run as one member (Codex multi-agent, Claude Code teams) is metered as one member, and its member limits are its budget. The swarm's own tools make no model calls.

**Bus channels.** swarm-communication.md leaves to this design how limits treat its channels.
- Its storm controls (payload size, rate, inbox cap) are bus rules, not Inspect limits. They never raise `LimitExceededError` and never touch a swarm node.
- The swarm's communication tools make no model calls, so no swarm node is checked inside them, and a message costs its sender and its reader only the generations around the tool calls.
- **Waiting in `swarm_wait`** ([swarm-wait.md](swarm-wait.md#time)) is wall-clock time inside a tool call. It counts towards the member's time limit, the swarm's time cap and the sample's time limit, as any tool call does. `swarm_wait` opens no Inspect wait of its own, so the wait counts as working time at a sample `working_limit`, as a tool blocked on an event does. This design keeps it so: whether a wait counted as waiting time would advance the sample's working clock would depend on what the other members were doing ([Each limit kind](#each-limit-kind)), and member working limits are rejected anyway. The idle-time metric measures these waits separately ([swarm-wait.md Metrics](swarm-wait.md#metrics)).
- A stop releases every wait at once (step 0 of [Stopping](#stopping)), so a waiting member neither blocks the grace period nor needs the hard stop.

**Compaction.**
- Summary compaction is a generation: metered, counted as a turn, refused before dispatch once a node is reached. It checks the message limit against the summarisation input, which can trip a member's message limit one message early.
- Native compaction is metered by the lever and checks active token and cost limits before dispatch, so a soft stop refuses it before the provider call. Under `CompactionAuto`, a native compaction that trips a node is caught. Auto logs "Native compaction failed" and falls back to summary compaction, which is refused before dispatch, and the error reaches the member. That costs one misleading warning, not an extra call.
- Compaction thresholds are about context windows, not budgets. A member near its share still compacts when its context fills.

**Approvals and monitors.** Approval, review and in-process sentinel model calls run with token, cost, turn and working limits suspended (`suspend_limits()`), so no cap, closed lever or reached sample limit of those kinds refuses or charges them; message and time limits still apply. A stop ends one only by cancelling the scope it runs in, when [Stopping](#stopping) cancels that scope (the controller's and a held member's callback chain at once, a member's at the hard stop), and the ledger leaves their usage unattributed.

**Nested swarms.** Which swarms hold a sample limit a nested swarm meets is in [Sample limits are held](#sample-limits-are-held).

**Sample limit overrides.** An operator can retune the sample's time, token and message limits while it runs (`src/inspect_ai/util/_limit_overrides.py`); `tests/test_swarm_limits.py` covers the swarm's side:

- The derived cap amounts, and the amounts taken from them (the ledger's `caps`, split shares, the caps `swarm_budget()` reports), are fixed at swarm start; usage, `swarm_budget()`'s `used` and the ledger's `overshoot` are measured against those fixed amounts.
- A check that consults the sample's own node reads its live limit, so a retune changes what later such checks refuse; what the watch sees is [Sample limits are held](#sample-limits-are-held), The watch.
- A stop that has begun keeps its reason, its closed levers and any error already held.
- The derived time cap's timer and the sample's deadline are independent.

## Alternatives considered

**Ledger from model events.** Sum each member's `ModelEvent` usage, charging cache replays zero.
- No private fields.
- It needs every call's event to sit in the member's spans, so a call whose event goes to another sink or span would be missed; the lever meters by context instead.
- The lever is a node the swarm needs anyway for stopping, so its meter comes free. Events remain the source for counts.

**Metering cost in the token tree.** Pair each cost node with a token-tree node that shares its accumulator and checks it in the token check.
- It would let a cost cap raise on the call that crosses it even where cost nodes were checked only at the next dispatch.
- Twice the nodes, and a call that crossed a pair would raise both of its nodes in one error. Inspect checks every tree in one pass, so a cost node already raises on the call that crosses it.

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

**Hold the limit and return normally.** Later solvers would run, though every check that still finds the limit reached would refuse their calls, and Inspect's exit check records a limit only when it is exceeded, so a limit reached exactly would leave the sample with no limit recorded. Re-raising ends a swarm arm the way it ends a single-agent arm.

**Skip the final step when a limit is held.** Simpler to state, but it would also drop final steps that make no model call, such as an artifact task's test suite in the sandbox. Running the final step and holding its refusals keeps them, at the cost of a refused call, which is free.

**Hold only token, cost and turn limits**, the kinds Inspect's guarantee covers. A sample message limit reached in a member's own conversation is held when its error is delivered to a holding site ([Sample limits are held](#sample-limits-are-held), Where), and holding it gives the other members the same orderly stop; leaving it out would need a rule of its own for one kind.

**Let a held limit outrank a foreign error.** The sample would always show its limit, but a crash during the stop would be hidden behind it. The swarm propagates the foreign error, so a crash is not replaced by the held limit; how the runner then records it, which can be by an earlier stopping leaf, is Inspect's classification ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)).

**Remove `reserve`, or default it to zero, or derive the time cap from `grace`.** Removing it or zeroing it leaves no planned headroom before the sample's deadline, which stays a separate hard stop, so the sample's cancel scope can cut the stop off as it begins, and removing it would make every logged `Budget` that names it fail validation on replay. Deriving the margin from `grace` ties two fields together and changes the time cap of every existing task.

## Compatibility and migration

- **inspect_ai internals used.** The swarm subclasses Inspect's private limit classes and reads private state: the limit trees' suspension, the sample's limit snapshot after the solvers, the limit-scope marker, the active sample and its checkpointer, the transcript subscription the ledger follows, and model information for the cost-data check. They are used in [`_budget.py`](../src/inspect_swarm/_budget.py), [`_background.py`](../src/inspect_swarm/_background.py), [`_ledger.py`](../src/inspect_swarm/_ledger.py), [`_member.py`](../src/inspect_swarm/_member.py) and [`_control.py`](../src/inspect_swarm/_controller/_control.py): for example, the owner imports the limit-scope check, and the ledger subscribes to the transcript. This is allowed (decision: Ransom, 2026-10-07). They are pinned by tests in this repository ([Tests](#tests)), so an inspect_ai change that breaks them fails CI here.
- **No inspect_ai changes for limits.** The swarm's other inspect_ai prerequisites come from swarm-api.md and swarm.md, not from this design. Raising for bridged members relies on the bridge's limit routing ([Bridged generations](#bridged-generations)). It also relies on Inspect's combined limit errors, on limit errors leaving tool calls ([Limit errors inside tools and handoffs](#limit-errors-inside-tools-and-handoffs)) and on the bridge's kept limits ([Bridged generations](#bridged-generations)). Holding sample limits relies only on what Inspect guarantees a runtime ([How errors reach the runner](#how-errors-reach-the-runner)). [Not this design](#not-this-design) lists the inspect_ai and ledger changes that would relax the ledger's completeness rules.
- **`swarm()` arguments in the log.** `Budget` and a member's limits are logged as their fields, by swarm-api.md's rule, so they are part of the task identifier and are rebuilt on replay ([The budget parameter](#the-budget-parameter)).
- **Statuses, stop reasons and the ledger's meaning.** Member statuses include `sample_limit:<type>` and stop reasons `sample_limit`, which the operator's agent list shows as it shows the others. The ledger's fields and version are those of every other run; `stop_reason`, `ended_by` and `interrupted` mean what [How the ledger records the ending](#how-the-ledger-records-the-ending) says, and older logs read the same. Analysis passes statuses and reasons through as strings, and the log viewer has no enumeration of them. Analysis that finds budget endings by `swarm_cap` must also look for sample limits: match `ended_by` against `sample_limit:<type>`, which is evidence that a sample limit was involved, not proof of a hold; the field also names `operator` and `unknown` causes ([How the ledger records the ending](#how-the-ledger-records-the-ending)). The sample's own recorded limit or error says what ended the sample.
- **Tasks with later solvers.** Whether later solvers run depends on what leaves the swarm's solver: the swarm raises by its own precedence ([Sample limits are held](#sample-limits-are-held), What the swarm raises), Inspect's ownership decides whether a tool, handoff or caller consumes it ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)), and a swarm that raises nothing returns normally. A held sample limit that is raised to the runner ends the sample as a single agent's does.
- **Eval logs.** The ledger is an evidence event and a store entry, both versioned; the event type is [swarm-event-types.md](swarm-event-types.md)'s, and limits add none. Which swarm nodes write a `SampleLimitEvent` is [Swarm nodes](#swarm-nodes), Messages, so attribute a limit event by its context and the spans around it; the member's status and the sample's outcome say what the limit did to the run.
- **Checkpoint and resume.** On resume inspect_ai restores each member's history, transcript events and store and the sample's root limit nodes (`inspect_ai.util._checkpoint.sample_runtime`), but not the swarm's bus and board state or its cap nodes. Members would remember a board that no longer exists, and swarm nodes would restart from zero, so a resumed swarm could overspend its cap. Resume is out of scope for swarms (swarm.md's [Not this design](swarm.md#not-this-design)), so a swarm refuses checkpointing: before any member runs, `SwarmRun.run()` raises `PrerequisiteError` if `sample_active().checkpointer` is not inspect_ai's no-op checkpointer, and the message says to turn checkpointing off for the task (decision: Ransom, 2026-10-29). It does not turn checkpointing off itself. The ledger keeps its `resumed` field and analysis its `swarm_resumed` column, so older logs in which it is true read the same; a swarm that runs records `false`.

## Security

- **What reaches this code.** Model usage numbers and prices from providers, member names from the task's roster, and limit values from task parameters. Model output and tool arguments do not reach it; the ledger records numbers, statuses and model names, not content.
- **A member cannot raise its own budget.** Nodes, levers and shares live in the host process. A member's tools, including bridged tools and code in the sandbox, have no handle on them, and stop causes are set only by the runtime.
- **A held sample limit cannot be forged or used to extend the budget.** Holding recognises a sample limit by the identity of its node, which only Inspect creates; a model or a sandboxed tool cannot construct one, and agent code that raises its own `LimitExceededError` with no sample node in it is not held; the ordinary ownership rules decide what it ends (a sourceless `custom` stop ends only its member or background child). Holding grants no budget: a member that catches the limit gains nothing, since Inspect refuses the later dispatches the limit applies to while it stays reached, and the stop the hold begins closes the levers ([Stopping](#stopping)). What a retune changes is [Interactions](#interactions), Sample limit overrides.
- **Spending to deny the others.** Under `split="pool"` one member can spend the whole budget; that is the condition being measured. `"equal"` or weights bound each member when that is unwanted.
- **Log contents.** The ledger is JSON data in an evidence event, rendered generically ([swarm-event-types.md Security](swarm-event-types.md#security)).

## Tests

All run on mock models (mockllm with scripted outputs, usage and `ModelCost`, or scripted test models), with no network or Docker; async tests run on asyncio and trio by default through `tests/conftest.py`, apart from cases a backend cannot express, which run on one: the budget, derivation, nodes, the watch and the ledger in `tests/test_budget.py`; stopping, statuses, classification at every site, holding and what the swarm raises and records in `tests/test_swarm_limits.py`; the final step in `tests/test_final.py`; and background work in `tests/test_background.py` and `tests/test_background_members.py`. The Inspect behaviour this design relies on ([What the swarm relies on from Inspect](#what-the-swarm-relies-on-from-inspect)) is pinned by tests among them, so an inspect_ai change that breaks it fails CI here. Bridged members' limits, stops and kept errors run in portable CI through a scripted CLI that serves its generations through Inspect's own bridge error forwarding (`cli()` in `tests/swarm_runtime.py`). No test of this design needs a model provider: the live CLI tests in `tests/test_bridged_messages.py`, which need `--runslow`, Docker and provider keys, cover messaging, not limits.

## Not this design

Adjacent problems noticed and left out, for Ransom to file if wanted:

- **Nested `working_limit()` is never enforced** (inspect_ai). Only the sample's root node is polled, so `run(agent, limits=[working_limit(t)])` silently does nothing.
- **The working-limit warning's wording** (inspect_swarm). The warning `derive_caps()` logs for a sample working limit still says that members waiting on each other's connections barely advance it; Inspect now counts a wait only where no known work overlaps it, so the reason should name that dependence instead.
- **Judging native compactions per call** (inspect_swarm). Native compactions have model events, opened at invocation and completed with their usage, error or cancellation; the ledger counts them but still clears `total_complete` for every run whose swarm used a model of a native-compaction provider ([The ledger](#the-ledger)). Judging them per call, like generations, would let a fully priced run that compacted natively, or never compacted, report a complete total.
- **Errored model events keep no status code** (inspect_ai). Recording the provider's HTTP status, and whether any output streamed, would let the ledger count a verified pre-inference rejection (such as HTTP 429) as zero spend instead of unknown.
- **`CompactionAuto` swallows a `LimitExceededError` from native compaction** (inspect_ai) and logs it as a compaction failure before falling back.
- **Checkpoint and resume of nested limit nodes** (inspect_ai and inspect_swarm). Only sample roots are restored, which is why a swarm refuses checkpointing ([Compatibility and migration](#compatibility-and-migration)).
- **Per-member waiting time** for the latency metrics (inspect_swarm metrics work).
- **Urgent messages and limits.** [swarm-communication.md](swarm-communication.md#urgent-messages-and-steering) proposes opt-in urgent messages that cancel a member's in-flight turn. How such a cancellation interacts with the soft stop, grace and hard stop, and how the ledger counts the cancelled call, is left to be designed with urgent messages (decision: Ransom, 2026-10-13).
- **Holding a limit that is not the sample's when it is reached alone.** A caller's `run(swarm(...), limits=[token_limit(n)])` limit, or an outer swarm's cap or closed lever met by a swarm nested in one of its members, reached without the sample's limit, stays foreign: when its error leaves a member or the final step's code, it ends the swarm as any foreign error does ([Exhaustion and errors](#exhaustion-and-errors), Foreign errors), without the orderly stop. Holding it too would give them the orderly stop.
- **A conversation that no longer fits the message limit active at copy-out** (inspect_ai). Copy-out can refuse the conversation the swarm's `AgentState` holds ([How errors reach the runner](#how-errors-reach-the-runner), Copy-out). Two configurations reach it: a message scope of `as_solver()`'s own larger than the one active outside it, and a live retune of the sample's message limit below the input's length. Nothing in this repo, its examples or its satellites uses the first.
- **A warning for `synthesize` under a held sample limit.** When a solver's swarm holds a live cost or token sample limit during solving, a chain that ends with `synthesize` usually does not synthesize: the final step's call finds the limit still reached, unless a retune raised it or the model cache answers and the other checks permit it, and the error the swarm held is raised either way. A swarm a scorer runs after the solvers holds no sample limit, so this does not arise there. The swarm could warn at start when `synthesize` is in the chain and the sample has such a limit; whether the warning would be noise for runs that usually end by submission is open.
- **An owner for callback background work.** Background work started by the controller, the verifier or the final step goes to the target it inherits: the sample's task group at top level, whose errors do not reach the runtime, and an outer member's owner when nested. No callback in the source, examples or satellites starts any ([swarm-background-members.md](swarm-background-members.md#not-this-design)).
