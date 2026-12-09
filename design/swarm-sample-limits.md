# Inspect Swarm: catching sample limits

## Overview

When a swarm meets one of the sample's own limits today, it fails: the member whose call reached the limit ends `errored`, every other member is cancelled at once, and the final step does not run. To avoid that in the usual case, the swarm stops itself at 95% of the sample's cost and token limits, keeping a 5% reserve for the calls still in flight when it stops.

This design has the swarm's runtime catch a sample limit instead. When a member, its background work, the controller, the verifier or the final step meets the sample's token, cost, turn or message limit, the runtime holds the error and stops the swarm exactly as it stops on its own caps: no new work starts, members get the grace period to finish what they have in flight, and the rest are cancelled. It then runs the final step, whose model calls the reached limit refuses, writes the record and the ledger, and raises the held error, so Inspect records the sample's limit as it would for a single agent. Because the stop is now orderly at the sample's own limit, derived cost and token caps need no reserve: by default the sample's cost and token limits are the swarm's caps. The sample's time limit still ends the sample by cancellation, which no runtime can hold, so `Budget.reserve` stays and now applies to the derived time cap alone.

## Why

[swarm-limits.md](swarm-limits.md) set the swarm's budget to stop below the sample's limits because a sample limit could not be stopped on in an orderly way: its error failed the swarm. Inspect now guarantees that a sample token, cost or turn limit reached anywhere under a runtime reaches that runtime as a `LimitExceededError` it can hold while it stops its agents and then re-raise for the runner to record, and that every later dispatch is refused with that limit meanwhile ([limit-handling.md, What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on), guarantees 1 to 4). Its list of what the swarm can then simplify names the reserve ([What inspect_swarm can delete or simplify](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-inspect_swarm-can-delete-or-simplify)).

The reserve costs the swarm in three ways today:

- **A swarm arm gets less budget than the arm it is compared with.** A task sets `cost_limit=B` once so that a single-agent arm and a swarm arm read the same number, but the swarm spends at most `0.95 * B` before it stops, plus overshoot. The two arms differ in the solver and in the budget.
- **The reserve is best effort, and when it fails the swarm fails.** The overshoot it must absorb is bounded only by the calls holding connection slots, which with 10 connections and 200,000-token contexts is 2 million tokens ([The final step and the reserve](swarm-limits.md#the-final-step-and-the-reserve)). A stop that overruns it, a call that crosses both the cap and the sample's limit, and every run under `Budget(derive=False)` end the way the spike below shows.
- **A sample limit throws away the run's evidence.** A spike against the current code (two members under a \$10.50 sample cost limit, one making \$1 calls until stopped, one sleeping for 5 seconds as a member in a long tool call does) gave:

  | Budget | Sample ends on | Members | `stop_reason` | `ended_by` | `interrupted` | `total_complete` |
  |---|---|---|---|---|---|---|
  | `Budget()` (cap \$9.975) | nothing: the swarm returns normally | `swarm_cap`, `submitted` | `swarm_cap` | `None` | false | true |
  | `Budget(derive=False)` | its cost limit | `errored`, `cancelled` | `None` | `sample_limit:cost` | true | false |

  Under the sample limit the sleeping member was cancelled at once instead of being given grace, and the totals became lower bounds.

The users are the capability-scaling experiments ([swarm.md](swarm.md)), whose comparisons rest on every arm reading the same budget, and ORBIT's port ([swarm-orbit.md](swarm-orbit.md#s4-a-budget-that-sets-no-caps-of-its-own)), whose runs end at the sample's limits under `Budget(derive=False)`.

## Goals and non-goals

### Goals

- A sample token, cost, turn or message limit that reaches the swarm's runtime stops the swarm in the same orderly way as its own caps, and is then raised so that Inspect records it as the sample's limit.
- Derived cost and token caps with no reserve: by default the swarm can spend what the sample allows, as a single agent can.
- Settle what the change means for time and working limits, final steps that make model calls, approval, review and sentinel calls, `Budget.reserve`, and the ledger's `ended_by`.

### Non-goals

- Holding a limit that ends the sample by cancellation: the sample's time and working limits, and an operator interrupt. No runtime can hold a cancellation ([Time and working limits](#time-and-working-limits)).
- Running a model-calling final step after a sample token, cost or turn limit is reached. Inspect refuses every unsuspended dispatch under it (guarantee 3), so `synthesize` and a verifier that calls a model cannot run then ([The final step](#the-final-step)).
- Holding limits entered outside the swarm that are not the sample's: a caller's `run(swarm(...), limits=[...])` limit, or an outer swarm's caps and levers as seen by a swarm nested in one of its members ([Not this design](#not-this-design)).
- Any change to explicit caps, shares, member limits, the soft stop's mechanics, the ledger's coverage rules or inspect_ai.

## Current behaviour

### What Inspect guarantees a runtime

Inspect guarantees ([What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)), for work in tasks the runtime owns, which the swarm meets by installing a background target per member (`MemberBackground` in `src/inspect_swarm/_background.py`):

- a sample token, cost or turn limit reached by any of its agents' calls, native or bridged, in a tool, handoff, subagent or filter, reaches the runtime as a `LimitExceededError` whose `limits` include the sample node's error (guarantee 1);
- while it stays reached, every later unsuspended dispatch under the sample, the runtime's own calls included, is refused before dispatch with that error, combined with every other node reached since (guarantee 2);
- the runtime may hold the error, stop its agents, write its ledger and re-raise it, bare or as the first leaf of a group, and the runner records it as the sample's limit (guarantee 3);
- if the error is dropped, the sample's exit check records a sample limit that is exceeded when the solvers return normally (guarantee 4).

A sample message limit reached in a member's own conversation, outside a tool or handoff, reaches the runtime the same way; inside a tool or handoff it stays a tool error or handoff message. Approval, review and in-process sentinel calls run with cost, token, turn and working limits suspended, so a reached limit of those kinds neither refuses nor charges them. The sample's time and working limits end the sample by cancellation and are outside these guarantees.

A spike checked the refusal against the inspect-ai the swarm installs: once a \$1.50 sample cost limit had been crossed, a call made under a member's closed lever was refused before dispatch with one error whose limits were the sample's cost limit and then the lever's, and the sample's usage did not change.

### How the swarm meets a sample limit today

- **Deriving caps.** `derive_caps()` in `src/inspect_swarm/_budget.py` derives each of the cost, token and time caps left `None` as `L * (1 - reserve) - u` from the sample's limit `L` and its usage so far `u` (`sample_limits()`), and refuses a derived cap at or below zero with `ValueError`. The runtime enters a `SwarmCostNode` and a `SwarmTokenNode` for the cost and token caps (`_swarm.py`, `SwarmRun.run()` in `_controller/_control.py`). An explicit cap above the sample's remaining limit is applied with a warning that the sample's limit will end the swarm first, without a final step. Shares divide the cap (`share_nodes()`), and `swarm_budget()` reports the cap nodes' limits and usage.
- **The cap's stop.** A cap node calls the runtime's `stop("swarm_cap")` before it raises (`SwarmNode.exceeded`), so the swarm stops even when the cap's error never reaches a wrapper.
- **Ownership.** Where an error leaves a member's agent (`_run_member()` with `classify_errors()` in `_member.py`), a background task (`MemberBackground._run()`), the controller (`SwarmRun._run_controller()`) or the verifier (`SwarmRun._take_verdict()`), a limit error is the swarm's only when every limit in it is a cap, one of that site's own nodes or a nested swarm's node (`owns()`). A sample limit is none of these, so it is foreign: the member ends `errored` and calls its fatal callback, a background error fails the member, and a controller's or verifier's error leaves its task. The members' task group then cancels every other member.
- **The end.** `SwarmRun.run()` skips the final step when any error ended the members' task group, writes the record with `provisional: true` and the ledger in its `finally`, and raises the error. The ledger's `ended_by` comes from `_exhaustion()`: `sample_limit:<type>` from the error's first sample limit, or for a cancellation the cause the sample shows (`_sample_cause()`); `interrupted` is set whenever the final step did not complete.
- **Time.** The time cap is a timer task (`SwarmRun._time_cap()`) that calls `stop("swarm_time")`. Grace is clipped to half the sample's remaining time (`SwarmRun._grace_now()`), so the final step keeps the other half. The sample's time limit is a cancel scope around the solvers.
- **The final step** (`SwarmRun.run()`, inside the final meter) verifies the submissions left unverified (`_verify_left()`), takes an artifact task's final verdict (`_take_final_verdict()`), calls `synthesize` when the chain reaches it (`synthesize_answer()`), and sets the final answer (`finalise()`). A verifier is task code and may or may not call a model.

### Who uses the reserve

`Budget.reserve` is set only by its default in `src/`. Tests set it to check validation and derivation (`tests/test_budget.py`, `tests/test_swarm_limits.py`). The docs state the 95% stop in `docs/budget.qmd` (its overview, field table and sweep bullets) and `docs/index.qmd`, and show the field in `docs/analysis.qmd`'s example ledger. `examples/budget_sweep.py` uses `Budget(split=...)`. No satellite repo constructs a `Budget`: inspect_swe and inspect_flow do not, and the one sibling that imports inspect_swarm, the viewer's end-to-end fixture in ts-mono, builds a swarm with the default budget.

Sample limits reach the runtime as errors only for token, cost, turn and message. Time and working limits reach it as cancellations, except when a checkpoint restore finds either already spent; swarms refuse checkpointing (`_refuse_checkpointing()`), so that case does not arise.

## Design

### Which errors the runtime holds

A **sample limit** is one of the sample's own token, cost, turn and message nodes, the roots `sample_limits()` returns, recognised by identity as `_exhaustion()` already does.

A limit error is **held** when at least one of its limits is a sample limit and every other limit in it is one the site that receives it already counts as its own (`owns()`: the caps, that site's nodes, a nested swarm's nodes, and for a member its stop of itself). An error that also holds any other limit, such as one agent code entered itself or a caller's `run()` limit, stays foreign as a whole and propagates as today.

Every site that decides ownership today holds such an error: the member wrapper, the member's background owner, the controller, the verifier, and the final step. Each takes held leaves out of a group as it takes its own leaves out today, including the group trio raises when a cancellation arrives while errors are raised. Holding a leaf does three things, synchronously:

- the runtime records the error, in the order held;
- the runtime calls `stop("sample_limit")`, which, as every `stop()`, does nothing when a stop has already begun;
- the site ends as it ends on its own limit: a member ends with status `sample_limit:<type>` after draining its background work, a background task ends alone, the controller's `run` ends, a verification leaves its submission unverified, and the final step ends.

A held error never calls the member's fatal callback and never fails the swarm. Cost check: one predicate beside `owns()` and one runtime method; the five sites already split their errors by ownership.

The type in `sample_limit:<type>` is that of the error's first limit. A sample limit is entered before any swarm node, so it leads every held error.

### Member statuses

The closed set of member statuses gains `sample_limit:<type>`: the member's call, or a call in its synchronous work, met the sample's limit of that type. Once a sample token, cost or turn limit is reached, every member that tries another call is refused with it, ahead of its closed lever, so the members that stop at a refused call end `sample_limit:<type>` rather than `stopped`. A member whose agent returns without another call keeps the status its return gives, and one still running after grace ends `cancelled`, as today. `MemberHandle.status`, the result record and the ledger use the set unchanged otherwise.

### The stop

`sample_limit` joins the closed set of stop reasons. The stop it begins is the procedure every stop follows ([Stopping](swarm-limits.md#stopping)): close (the controller is cancelled, `start()` refuses, the bus closes), soft stop, grace clipped to half the sample's remaining time, hard stop. The soft stop adds little for a reached token, cost or turn limit, since the limit already refuses every member's next call, but its other steps still matter: a member in a long tool call gets grace instead of being cancelled at once, a member in `swarm_wait` is released, and no member starts.

A held limit reached while another stop is already under way does not change `stop_reason`. A call that reaches an explicit cap and a sample limit together raises one error holding both: the cap's node begins the stop with `swarm_cap`, as today, and the runtime holds the error.

### The final step

The final step runs whenever no foreign error ended the swarm, whether or not a limit is held. It is unchanged; what changes is that a sample limit it meets is held:

- A model call it makes under a reached sample token, cost or turn limit is refused before dispatch (guarantee 2) and costs nothing. The refusal is held, the final step ends, and the record keeps the provisional answer with `provisional: true` ([swarm-scoring.md The provisional answer](swarm-scoring.md#the-provisional-answer-and-finalisation)). For example, a chain ending in `synthesize` keeps the answer the chain gives without it, with the reason `not_synthesized`.
- A final step that makes no model call completes: `first`, `last` and `vote`, and verifiers and artifact final verdicts that call no model, such as a test suite run in the sandbox. Its answer is final.
- Approval, review and sentinel calls inside it are not refused ([Approval, review and sentinel calls](#approval-review-and-sentinel-calls)).

A task that needs a model-calling final step after a budget ending sets an explicit cap below the sample's limit, `Budget(cost=0.9 * B)` under `cost_limit=B`, and the final step then has the difference.

### What the swarm raises

After the record, the ledger and the metrics are written:

- **Only held limits.** The swarm raises one limit error combining every limit it held, as Inspect combines a group's limit errors (`combined_limit_error()`: one per node, by entry order), so its first limit is a sample limit and the runner records it as the sample's limit. The output the final step or the provisional answer set stays on the `AgentState`, which `as_solver()` copies to the task state.
- **A foreign error as well.** A foreign error that ended the swarm, before or after a limit was held, outranks the held limits: the swarm raises one group whose first leaf is the foreign error and whose last is the combined held error, and the runner records the error. This is Inspect's own ranking where an error and a limit meet ([limit-handling.md, Precedence](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#precedence)), and today's swarm already fails on such an error.
- **A cancellation from outside** (the sample's time or working limit, an operator interrupt) is raised as it is, as today. The held limits are not raised, and the ledger still names the first of them.

A sample limit error that agent code catches and drops is not held. The next call any member, the controller, the verifier or the final step makes is refused with it, and that refusal is held. If no call follows, the swarm ends normally and Inspect's exit check records the limit when it is exceeded (guarantee 4); `ended_by` is then empty, since the swarm saw no evidence.

### The ledger

The ledger's fields and version are unchanged; three of them change meaning:

- **`stop_reason`** can be `sample_limit`, when a held limit began the swarm's stop.
- **`ended_by`** is `sample_limit:<type>` from the first limit the swarm held, whatever followed it: a foreign error or a later cancellation does not replace it. With nothing held it is derived as today. It no longer means that a stop overran the reserve: whether the swarm stopped in order is read from `interrupted` and the members' statuses.
- **`interrupted`** is set only when a foreign error or an outside cancellation ended the swarm. Held limits alone, including one that ended the final step, leave it false, so `total_complete` can hold for a run that ended on a sample limit.

| Ending | `stop_reason` | `ended_by` | `interrupted` | The sample |
|---|---|---|---|---|
| A sample cost limit is reached by a member's call | `sample_limit` | `sample_limit:cost` | false | records its cost limit |
| An explicit cap and the sample's cost limit are reached by one call | `swarm_cap` | `sample_limit:cost` | false | records its cost limit |
| A controller's stop, then the sample's token limit in grace | `submitted` | `sample_limit:token` | false | records its token limit |
| A sample limit, then a member crashes in grace | `sample_limit` | `sample_limit:<type>` | true | records the crash |
| The sample's time limit cancels the swarm | as today | `sample_limit:time` | true | records its time limit |

### Derived caps without a reserve

- **Cost and tokens.** A cost or token cap left `None` under `derive=True` is derived as the sample's remaining limit at swarm start, `L - u`, with the sample node's metering type for tokens. The swarm enters no node for it: the sample's own node is the stopping rule, and the runtime stops on it by holding its error. The derived number is still the cap everywhere it is reported: the ledger's `caps`, the base that `split` divides into shares, and `swarm_budget()`, which reports for a derived kind the sample's usage since the swarm started as `used`. The ledger's `overshoot` for a derived kind is measured against the sample's node: its usage since the swarm started, minus the cap.
- **A derived cap at or below zero** (the sample's limit already used up before the swarm) is refused at start with `ValueError`, as today; its message no longer suggests lowering the reserve for cost and tokens.
- **Time.** A time cap left `None` is derived as today, `L * (1 - reserve) - u`, and stops the swarm with `swarm_time` through its timer.
- **Explicit caps** are unchanged: a cap node with the cap's stop. The warning for an explicit cap above the sample's remaining limit says that the sample's limit will then stop the swarm and refuse the final step's model calls.
- **`derive=False`** derives nothing, as today: no time cap, and no cost or token cap to report or to split. The sample's token, cost, turn and message limits are held as under `derive=True`, so they too stop the swarm in order before they are raised.

### `Budget.reserve`

`reserve` stays, with its default of `0.05` and its validation, and applies only to the derived time cap:

```python
reserve: float = 0.05
"""Fraction of the sample's time limit held back when the time cap is derived, so that the swarm stops, gives its members grace and runs its final step before the sample's time limit cancels it."""
```

Removing it, or defaulting it to zero, would put the derived time cap on the sample's own deadline, and the sample's cancel scope would cut the stop off at the moment it began. Keeping the field keeps every logged `Budget` valid on replay and every task identifier unchanged.

### Time and working limits

Unchanged. The sample's time limit and working limit end the sample by cancelling it, which the runtime cannot hold: its `finally` writes the record and the ledger, and `ended_by` comes from the cause the sample shows, `sample_limit:time` or `sample_limit:working`, unless a limit was already held. The derived time cap, with the reserve, stops the swarm in order before the sample's time limit. A sample working limit stays unreliable under a swarm, and the swarm still warns when one is set ([Each limit kind](swarm-limits.md#each-limit-kind)).

### Approval, review and sentinel calls

These calls run with cost, token, turn and working limits suspended. A reached sample limit of those kinds does not refuse them and they never raise one, so they neither begin a held stop nor are stopped by it: one pending in a member during grace, or in a verifier during the final step, still calls its model. Grace bounds the member that makes it, and the hard stop cancels it. Their spend is in the sample's usage and unattributed in the ledger, as today. The agent bridge still refuses new bridged requests and host-tool calls once it keeps a limit, suspended or not.

### Bridged members and nested swarms

- **Bridged members.** A bridged generation's sample limit reaches the member wrapper when the CLI exits, as every bridged limit does ([Bridged generations](swarm-limits.md#bridged-generations)), and is held there. The accepted rare case is unchanged: a bridged agent cancelled before its CLI exits loses the kept limit from the swarm, and Inspect's exit check records it when it is exceeded.
- **Nested swarms.** A swarm running inside a member of another holds a sample limit, stops in order and raises it. The error the outer member's wrapper receives holds the sample limit and the inner swarm's nodes, which are a nested swarm's to the outer wrapper, so the outer swarm holds it too and stops in order.

## Alternatives considered

**Keep the reserve.** No change, and the final step keeps room for model calls in the usual ending. But the swarm arm spends less than the arm it is compared with, the reserve covers overshoot only on a best-effort basis, and a sample limit still fails the swarm whenever the reserve is overrun or `derive=False` is set.

**Derive cost and token caps at the sample's remaining limit, as nodes.** The smallest code change: set the reserve to zero for these kinds and keep the cap nodes. But each such node duplicates the sample's: one call reaches both at once, so every budget ending is an error holding both, reported with `stop_reason` `swarm_cap` under `derive=True` and `sample_limit` under `derive=False`. A cost cap and the sample's cost node also sum the same calls from different starting points, so floating-point rounding can let either be reached first. Entering no node and reporting the derived number is simpler.

**Hold the limit and return normally.** Later solvers would run, as after a `swarm_cap` stop today, but their model calls would be refused by the same limit. Inspect's exit check records a limit only when it is exceeded, so a limit reached exactly would leave the sample with no limit recorded. Re-raising is guarantee 3's contract, and it ends a swarm arm the way it ends a single-agent arm.

**Skip the final step when a limit is held.** Simpler to state, but it would also drop final steps that make no model call: an artifact task's final verdict, which is often a test suite in the sandbox, and a verifier that checks a format. Running the final step and holding its refusals keeps them, at the cost of a refused call, which is free.

**Hold only token, cost and turn limits.** These are the kinds guarantee 1 covers. A sample message limit reached in a member's own conversation also reaches the runtime as an error, and holding it gives the other members the same orderly stop; leaving it out would need a rule of its own for one kind.

**Let a held limit outrank a foreign error.** The sample would always show its limit, but a crash during the stop would be hidden behind it. Inspect ranks an error ahead of a limit where the two meet, and the swarm follows it.

**Derive the time cap from the grace period instead of a reserve.** A margin of `grace` plus a share for the final step would say directly what the time is for, but it ties two fields together and changes the time cap's value for every existing task. The reserve already does this job for time.

**Remove `reserve`, or default it to zero.** Either puts the derived time cap on the sample's deadline ([`Budget.reserve`](#budgetreserve)). Removing it would also make every logged `Budget` that names it fail validation on replay.

## Compatibility and migration

- **Default runs end on the sample's limit.** Under the default `Budget()`, a run that spends its budget now spends to the sample's cost or token limit instead of 95% of it, the sample records that limit (`EvalSample.limit`), and solvers after the swarm do not run, as for a single agent that reaches it. Scorers run as for any sample that ended on a limit. A task that relied on a later solver running after a budget ending sets an explicit cap below the sample's limit.
- **`Budget.reserve`** keeps its name, default and validation, so logged budgets replay and task identifiers are unchanged. A budget that set it now changes only its time cap. Splits under `derive=True` divide the whole remaining limit, so a member's share in the sweep of [Budget splits as a sweep axis](swarm-limits.md#budget-splits-as-a-sweep-axis) is `b`, not `b * (1 - reserve)`.
- **Member statuses** gain `sample_limit:<type>`, which replaces `errored` for a member whose error was held, and replaces `stopped` for members refused by the reached limit after the stop. Members that today end `cancelled` when another member meets the sample's limit get grace first.
- **Stop reasons** gain `sample_limit`, which the operator's agent list shows as it shows the others (`_STOP_CATEGORIES` in `_operator.py`).
- **The ledger** keeps its version and fields; `stop_reason`, `ended_by` and `interrupted` change meaning as [The ledger](#the-ledger) says. Logs written before the change read the same. Analysis passes statuses and reasons through as strings, and the log viewer has no enumeration of them (checked in ts-mono).
- **`swarm_budget()`** reports the same caps for derived kinds as before, without the reserve, and the sample's usage as `used`.
- **`Budget(derive=False)`**, as ORBIT uses it: a sample limit is still raised and later solvers still do not run, but members now get the orderly stop and the final step runs.
- **Explicit caps, member limits and shares** behave as today, except that a sample limit met with one of them in the same error is held instead of failing the swarm.
- **inspect_ai**: no change. The design relies only on the guarantees [What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on) lists.

## Security

- **What reaches the new code.** Limit errors raised by Inspect's limit nodes, and the sample's limit nodes from `sample_limits()`. Model output, tool arguments and sandbox output do not reach it.
- **A held error cannot be forged from outside the process.** Holding recognises a sample limit by the identity of its node, which only Inspect creates. A model or a sandboxed tool cannot construct one; agent code that raises its own `LimitExceededError` with no sample node in it stays foreign, as today.
- **No new spending.** Holding refuses nothing Inspect does not already refuse, and a refused call costs nothing. A member cannot extend the budget by catching the limit: every later dispatch under the sample is refused with it.

## Test environment

None. Every behaviour here runs with mockllm and scripted costs on asyncio and trio, and bridged members through the portable bridge helper (`cli()` in `tests/swarm_runtime.py`), as the existing limit tests do. The slow bridged tests that need Docker and provider keys are not affected.

## Implementation plan

1. **Hold sample limits.** The held-error predicate beside `owns()`; holding at the member wrapper, the background owner, the controller, the verifier and the final step; the runtime's record of held errors and `stop("sample_limit")`; the `sample_limit:<type>` status and `sample_limit` stop reason, including `MemberHandle.status`'s docstring and the operator's stop categories; raising the held errors after the ledger, with a foreign error first; `ended_by` and `interrupted` as [The ledger](#the-ledger) gives them. Docs: the status table and Limits in `docs/members.qmd`, `stop_reason`, `ended_by` and `interrupted` in `docs/analysis.qmd`, the `derive=False` text in `docs/budget.qmd`, and the bridged case in `docs/restrictions.qmd`. Files: `src/inspect_swarm/_background.py`, `_member.py`, `_controller/_control.py`, `_ledger.py`, `_operator.py`, `tests/test_swarm_limits.py`, `tests/test_budget.py`, those docs. This step changes nothing for runs whose derived caps stop them first, so it can land alone.
2. **Derive cost and token caps without a reserve.** No cap node for a derived cost or token cap; the derived value for the ledger's `caps` and `overshoot`, for shares and for `swarm_budget()`; `reserve` applied to time only, with its docstring and the start-time messages. Docs: `docs/budget.qmd` (overview, field table, No derived caps, sweeps), `docs/index.qmd`, `docs/analysis.qmd`'s example and `swarm_budget()`'s docstring. Files: `src/inspect_swarm/_budget.py`, `_swarm.py`, `_ledger.py`, `_controller/_control.py`, `tests/test_budget.py`, `tests/test_swarm_limits.py`, those docs. After step 1, since without holding every derived budget ending would fail the swarm.
3. **The designs, as built.** [swarm-limits.md](swarm-limits.md): the Overview, Deriving caps, Stopping, Exhaustion and errors, The final step and the reserve (which becomes The final step), Budget splits as a sweep axis and open question 1. [swarm.md](swarm.md): the Reserve, Exhaustion and Provisional answer bullets. The passages that name the reserve or the old ending in [swarm-overview.md](swarm-overview.md), [swarm-scoring.md](swarm-scoring.md#the-provisional-answer-and-finalisation), [swarm-orbit.md](swarm-orbit.md#s4-a-budget-that-sets-no-caps-of-its-own), [swarm-sandbox-isolation.md](swarm-sandbox-isolation.md), [swarm-background-members.md](swarm-background-members.md) and [swarm-lean-open-problems.md](swarm-lean-open-problems.md), and the anchors [swarm-implementation-plan.md](swarm-implementation-plan.md) links. With step 2 or right after it.

## Open questions

None. The task asked for the choices above to be settled here; each is recorded in Design with the reason, and the losing options are under [Alternatives considered](#alternatives-considered).

## Not this design

- **Holding limits entered outside the swarm that are not the sample's.** A caller's `run(swarm(...), limits=[token_limit(n)])` limit, and an outer swarm's cap or closed lever met by a swarm nested in one of its members, reach the runtime the same way and are refused the same way, but they stay foreign: they cancel the inner swarm's members at once. Holding every limit entered outside the swarm's scope would give them the orderly stop too.
- **A warning for a model-calling final step under a derived budget.** A chain that ends with `synthesize` under derived cost or token caps never synthesizes when the run ends on its budget. The swarm could warn at start; whether the warning would be noise for runs that usually end by submission is open.
- **The cap's stop callback.** With derived caps gone, only explicit caps use `SwarmNode.exceeded`'s call to `stop("swarm_cap")`. Inspect's design notes that removing it would need the swarm to reconcile its caps when a member returns or drains; that is unchanged here.
