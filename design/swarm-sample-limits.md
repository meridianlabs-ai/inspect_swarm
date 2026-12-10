# Inspect Swarm: catching sample limits

## Overview

When a swarm meets one of the sample's own limits today, it fails: the member whose call reached the limit ends `errored`, every other member is cancelled at once, and the final step does not run. To avoid that in the usual case, the swarm stops itself at 95% of the sample's cost and token limits, keeping a 5% reserve for the calls still in flight when it stops.

This design has the swarm's runtime catch a sample limit instead. When a member, its background work, the controller, the verifier or the final step meets the sample's token, cost, turn or message limit, the runtime holds the error and stops the swarm exactly as it stops on its own caps: no new work starts, members get the grace period to finish what they have in flight, and the rest are cancelled. It then runs the final step, whose model calls the reached limit refuses to dispatch, writes the record and the ledger, and raises the first error it held, so Inspect records the sample's limit as it would for a single agent. Because the stop is now orderly at the sample's own limit, derived cost and token caps need no reserve: they are set at what the sample has left, and a derived cap counts as reached exactly when the sample's limit of its kind is, so the call that spends the budget begins the swarm's stop at once, labelled as the sample's limit. The sample's time limit still ends the sample by cancellation, which no runtime can hold, so `Budget.reserve` stays and now applies to the derived time cap alone.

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
- Derived cost and token caps with no reserve: by default the swarm can spend what the sample has left, as a single agent can.
- Settle what the change means for time and working limits, final steps that make model calls, approval, review and sentinel calls, `Budget.reserve`, and the ledger's `ended_by`.

### Non-goals

- Holding a limit that ends the sample by cancellation: the sample's time and working limits, and an operator interrupt. No runtime can hold a cancellation ([Time and working limits](#time-and-working-limits)).
- Running a model-calling final step after a sample token, cost or turn limit is reached. Inspect refuses every unsuspended dispatch to a provider under it (guarantee 2), so `synthesize` and a verifier that calls a model cannot run then, except on calls the model cache answers ([The final step](#the-final-step)).
- Holding a limit that is not the sample's when it is reached without the sample's: a caller's `run(swarm(...), limits=[...])` limit, or an outer swarm's cap or lever as seen by a swarm nested in one of its members ([Not this design](#not-this-design)).
- An owner for background work that the controller, the verifier or the final step starts; no callback starts any ([Background work](#background-work)).
- Any change to explicit caps, shares, member limits, the soft stop's mechanics, the ledger's fields or coverage rules, or inspect_ai.

## Current behaviour

### What Inspect guarantees a runtime

Inspect guarantees ([What a runtime can rely on](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#what-a-runtime-can-rely-on)), for work in tasks the runtime owns, which the swarm meets by installing a background target per member (`MemberBackground` in `src/inspect_swarm/_background.py`) and by running the controller, the verifier and the final step in its own tasks:

- a sample token, cost or turn limit reached by any of its agents' calls, native or bridged, in a tool, handoff, subagent or filter, reaches the runtime as a `LimitExceededError` whose `limits` include the sample node's error (guarantee 1);
- while it stays reached, every later unsuspended dispatch under the sample, the runtime's own calls included, is refused before dispatch with that error, combined with every other node reached since (guarantee 2);
- the runtime may hold the error, stop its agents, write its ledger and re-raise it, bare or as the first leaf of a group, and the runner records it as the sample's limit (guarantee 3);
- if the error is dropped, the sample's exit check records a sample limit that is exceeded when the solvers return normally (guarantee 4).

The controller, the verifier and the final step install no background target of their own, so work they start with `background()` goes to the target they inherit (`background()` uses an inherited target before the sample's task group): in a top-level swarm that is the sample's task group, whose errors do not reach the runtime, and in a swarm nested in another's member it is that outer member's owner; the [background members design](swarm-background-members.md#not-this-design) defers an owner for controllers, and no controller, verifier or synthesizer in the source, examples or satellites calls `background()`.

A bridged generation that reaches a limit gets a limit reply, and Inspect keeps the error inside the bridge until the CLI exits; only then does it reach the member's wrapper ([Bridged generations](swarm-limits.md#bridged-generations)).

A model call checks limits before it is dispatched and after it returns with `check_limits()`, which records the call in every node first and then checks every node of every tree from the sample's root down, raising one error that combines all the nodes reached. `TaskState`'s `token_limit` and `cost_limit` setters check with `check_token_limit()` and `check_cost_limit()` instead, which walk the ancestors and stop at the first node that raises. No bridge forwarding or swarm path sets those.

A sample message limit reached in a member's own conversation, outside a tool or handoff, reaches the runtime the same way; inside a tool or handoff it stays a tool error or handoff message. Approval, review and in-process sentinel calls run with cost, token, turn and working limits suspended, so a reached limit of those kinds neither refuses nor charges them. The sample's time and working limits end the sample by cancellation and are outside these guarantees.

A spike checked the refusal against the inspect-ai the swarm installs: once a \$1.50 sample cost limit had been crossed, a call made under a member's closed lever was refused before dispatch with one error whose limits were the sample's cost limit and then the lever's, and the sample's usage did not change. A second spike set `Budget(reserve=0.0)`, which derives the cost cap at the sample's remaining limit, under a \$10.50 sample cost limit with calls of \$1 and of \$0.10: in both, the call that spent the budget raised one error whose limits were the sample's cost limit, the derived cap, and the member's lever that the cap's stop had closed, in that order. The two nodes do not always meet on the same call, because the cap meters from zero and the sample's node from its usage at start: with \$0.10 spent before the swarm under a \$0.60 limit, calls of \$0.10 and \$0.40 put the sample's node at `0.6000000000000001`, over, and the cap at exactly its `0.5`; and a weighted token formula such as `(input * 0.1) + output`, which Inspect floors, rounds a fresh counter differently from the sample's. In both, only the sample's node raises, and no cap's stop runs.

### How the swarm meets a sample limit today

- **Deriving caps.** `derive_caps()` in `src/inspect_swarm/_budget.py` derives each of the cost, token and time caps left `None` as `L * (1 - reserve) - u` from the sample's limit `L` and its usage so far `u` (`sample_limits()`), and refuses a derived cap at or below zero with `ValueError`. The runtime enters a `SwarmCostNode` and a `SwarmTokenNode` for the cost and token caps (`_swarm.py`, `SwarmRun.run()` in `_controller/_control.py`). An explicit cap above the sample's remaining limit is applied with a warning that the sample's limit will end the swarm first, without a final step. Shares divide the cap (`share_nodes()`), and `swarm_budget()` reports the cap nodes' limits and usage.
- **The cap's stop.** A cap node calls the runtime's `stop("swarm_cap")` before it raises (`SwarmNode.exceeded`), so the swarm stops even when the cap's error never reaches a wrapper: when agent code catches it, when background work ends alone on it, and when a bridged CLI has received its limit reply but has not exited.
- **Ownership.** Where an error leaves a member's agent (`_run_member()` with `classify_errors()` in `_member.py`), a background task (`MemberBackground._run()`), the controller (`SwarmRun._run_controller()`) or the verifier (`SwarmRun._take_verdict()`), a limit error is the swarm's only when every limit in it is a cap, one of that site's own nodes or a nested swarm's node (`owns()`). The runtime and each member open a limit scope (Inspect's `limit_scope_marker()`), and every limit node entered inside one records it, in that task and in tasks started inside it; `entered_inside()` reads it, and `owns()` uses the member's scope to recognise a nested swarm's nodes. A sample limit is none of these, so it is foreign: the member ends `errored` and calls its fatal callback, a background error fails the member, and a controller's or verifier's error leaves its task. The members' task group then cancels every other member.
- **Limits that agent code enters.** A member's agent can enter its own limits: `run(child, limits=[token_limit(25)])`, and Inspect's deepagent dispatchers, which enter a subagent's limits. A call that crosses such a limit and a sample limit together raises one error holding both, ordered by entry, so the sample's first. `run()` returns an error only when every limit in it is one of its own, so this error propagates to the member's wrapper, where it is foreign today.
- **Nested swarms.** A swarm running in another's member runs under the outer swarm's caps and that member's lever, so a sample cost or token error it meets under the outer swarm's default budget also holds the outer swarm's cap, and its members' refused calls hold the outer member's lever once that is closed. Its runtime's `owns()` counts neither (`tests/test_swarm_limits.py` covers this boundary); the outer member's wrapper counts the inner swarm's nodes as a nested swarm's. A swarm can be nested only in a member: one started in a controller or verifier callback inherits the enclosing context's member, so it picks the outer swarm's operator-group name and `SwarmRun.run()` fails registering it, with Inspect's "The sample already has an operator group named 'swarm'" `ValueError`, before any of its members starts.
- **The end.** `SwarmRun.run()` skips the final step when any error ended the members' task group, writes the record with `provisional: true` and the ledger in its `finally`, and raises the error. The ledger's `ended_by` comes from `_exhaustion()`: `sample_limit:<type>` from the error's first sample limit, or for a cancellation the cause the sample shows (`_sample_cause()`); `interrupted` is set whenever the final step did not complete.
- **Time.** The time cap is a timer task (`SwarmRun._time_cap()`) that calls `stop("swarm_time")`. Grace is clipped to half the sample's remaining time (`SwarmRun._grace_now()`), so the final step keeps the other half. The sample's time limit is a cancel scope around the solvers.
- **The final step** (`SwarmRun.run()`, inside the final meter) verifies the submissions left unverified (`_verify_left()`), takes an artifact task's final verdict (`_take_final_verdict()`), calls `synthesize` when the chain reaches it (`synthesize_answer()`), and sets the final answer (`finalise()`). A verifier is task code and may or may not call a model.

### Who uses the reserve

`Budget.reserve` is set only by its default in `src/`. Tests set it to check validation and derivation (`tests/test_budget.py`, `tests/test_swarm_limits.py`). The docs state the 95% stop in `docs/budget.qmd` (its overview, field table and sweep bullets) and `docs/index.qmd`, and show the field in `docs/analysis.qmd`'s example ledger. `examples/budget_sweep.py` uses `Budget(split=...)`. No satellite repo constructs a `Budget`: inspect_swe and inspect_flow do not, and the one sibling that imports inspect_swarm, the viewer's end-to-end fixture in ts-mono, builds a swarm with the default budget.

Sample limits reach the runtime as errors only for token, cost, turn and message. Time and working limits reach it as cancellations, except when a checkpoint restore finds either already spent; swarms refuse checkpointing (`_refuse_checkpointing()`), so that case does not arise.

## Design

### Which errors the runtime holds

A **sample limit** is one of the sample's own token, cost, turn and message nodes, the roots `sample_limits()` returns, recognised by identity as `_exhaustion()` already does.

A limit error is **held** when any of its limits is a sample limit, whatever else it holds: the swarm's caps, shares, levers and member limits, a nested swarm's nodes, a limit agent code entered such as a member's `run(child, limits=[token_limit(25)])` or a deepagent subagent's, and a limit entered outside the swarm such as a caller's `run(swarm(...), limits=[...])` limit or an outer swarm's cap. No owner outside the swarm could take such an error: Inspect's `run(limits=...)` claims an error only when every limit in it is its own, and none is the sample's, so the error reaches the runner whether or not the swarm holds it on the way, and holding only adds the orderly stop. A limit error with no sample limit in it is decided by `owns()` as today.

Every site that decides ownership today holds such an error: the member wrapper, the member's background owner, the controller, the verifier, and the final step. Each takes held leaves out of a group as it takes its own leaves out today, including the group trio raises when a cancellation arrives while errors are raised. Holding keeps the error as raised, with every limit in it. Holding a leaf does three things, synchronously:

- the runtime keeps the error if it is the first held;
- the runtime calls `stop("sample_limit")`, which, as every `stop()`, does nothing when a stop has already begun;
- the site ends as it ends on its own limit: a member ends with status `sample_limit:<type>` after draining its background work, a background task ends alone, the controller's `run` ends, a verification leaves its submission unverified, and the final step ends.

A held error never calls the member's fatal callback and never fails the swarm. Cost check: one identity test over the error's limits beside `owns()`, and one runtime method. Four of the sites already split their errors by ownership; the final step does not (`synthesize_answer()` in `_final.py` re-raises every limit error, and what leaves the final step ends the swarm), so holding there is a new catch.

The type in `sample_limit:<type>` is that of the error's first limit. The sample's nodes are the first entered in the sample, and an error's limits are ordered by entry, with limits that have no entry order last, so a sample limit leads every held error.

### Background work

Holding covers what the runtime owns: each member's agent and the background work it starts, which the member's background owner contains, and the synchronous work of the controller, the verifier and the final step. These callbacks install no background owner of their own, as today: work a controller, verifier or final-step callback starts with `background()` goes to the target it inherits. In a top-level swarm that is the sample's task group, so its error cancels the swarm from outside; in a swarm nested in another's member it is that outer member's owner, which contains it as it contains the member's other work. No callback in the source, examples or satellites starts any, and an owner for it is the [background members design](swarm-background-members.md#not-this-design)'s deferred item.

### Member statuses

The closed set of member statuses gains `sample_limit:<type>`: the member's call, or a call in its synchronous work, met the sample's limit of that type. Once a sample token, cost or turn limit is reached, every member that tries another call is refused with it, ahead of its closed lever, so the members that stop at a refused call end `sample_limit:<type>` rather than `stopped`. A member whose agent returns without another call keeps the status its return gives, and one still running after grace ends `cancelled`, as today. `MemberHandle.status`, the result record and the ledger use the set unchanged otherwise.

### The stop

`sample_limit` joins the closed set of stop reasons. The stop it begins is the procedure every stop follows ([Stopping](swarm-limits.md#stopping)): close (the controller is cancelled, `start()` refuses, the bus closes), soft stop, grace clipped to half the sample's remaining time, hard stop. The soft stop adds little for a reached token, cost or turn limit, since the limit already refuses every member's next call, but its other steps still matter: a member in a long tool call gets grace instead of being cancelled at once, a member in `swarm_wait` is released, and no member starts.

A held limit reached while another stop is already under way does not change `stop_reason`. A derived cost or token cap is reached on every model call's limit check that reaches the sample's limit of its kind, and its node begins the stop with `sample_limit` as that check runs, handing the runtime the sample's limit error to hold at the same moment ([Derived caps without a reserve](#derived-caps-without-a-reserve)). Under the default budget, then, every cost or token budget ending begins its stop when the call's check reaches the limit, and the limit is held even when the error is late to reach a wrapper or never reaches one, as for a bridged CLI that has its limit reply but has not exited, or agent code that drops the error. A call that reaches an explicit cap and a sample limit together begins the stop with `swarm_cap`, as today, and the runtime holds the error where it arrives.

With no derived cap of that kind (`derive=False`, an explicit cap the sample's limit is reached before, or a sample turn or message limit), or when the limit is reached by a `TaskState` setter's per-kind check, which stops at the sample's node and never checks the cap, the stop begins when the first error holding the sample limit reaches a holding site. After a token, cost or turn limit is reached, that is the next call any member, the controller or the verifier makes, since each is refused with it. A bridged member's own error arrives when its CLI exits; a swarm whose only running members are bridged CLIs that keep running after their limit reply therefore begins its stop when the first of them exits ([Not this design](#not-this-design)).

### The final step

The final step runs whenever no foreign error ended the swarm, whether or not a limit is held. It is unchanged; what changes is that a sample limit it meets is held:

- A model call it makes under a reached sample token, cost or turn limit is refused before it is dispatched to a provider (guarantee 2) and costs nothing. A call the model cache answers is not refused: Inspect consults the cache before its pre-dispatch check, and a cache hit adds no usage, so a cached verifier or synthesizer call completes and the final step can finish as if no limit were reached. The refusal is held, the final step ends, and the record keeps the provisional answer with `provisional: true` ([swarm-scoring.md The provisional answer](swarm-scoring.md#the-provisional-answer-and-finalisation)). For example, a chain ending in `synthesize` keeps the answer the chain gives without it, with the reason `not_synthesized`.
- A final step that makes no model call completes: `first`, `last` and `vote`, and verifiers and artifact final verdicts that call no model, such as a test suite run in the sandbox. Its answer is final.
- Approval, review and sentinel calls inside it are not refused ([Approval, review and sentinel calls](#approval-review-and-sentinel-calls)).

A task that needs a model-calling final step after a budget ending sets an explicit cap below the sample's limit, `Budget(cost=0.9 * B)` under `cost_limit=B`, and the final step then has the difference.

### What the swarm raises

After the record, the ledger and the metrics are written:

- **Only held limits.** The swarm raises the first error it held, unchanged. Its first limit is a sample limit, which the runner records as the sample's limit, and the ledger's `ended_by` names the same limit. Limits reached later in the stop are not in it; each emitted its own limit event to the transcript when it was reached. The output the final step or the provisional answer set stays on the `AgentState`, which `as_solver()` copies to the task state.
- **A foreign error as well.** A foreign error that ended the swarm, before or after a limit was held, is raised as today, and the runner records the error. This is Inspect's own ranking where an error and a limit meet ([limit-handling.md, Precedence](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#precedence)), and today's swarm already fails on such an error.
- **A cancellation from outside** (the sample's time or working limit, an operator interrupt) is raised as it is, as today.

In the last two cases the held error is not raised; the ledger still names it in `ended_by`.

Under a derived cap of the limit's kind, the sample's limit is held from the moment the cap's check reaches it ([Derived caps without a reserve](#derived-caps-without-a-reserve)), so the swarm raises it at the end even when agent code catches and drops the error, or a bridged CLI is cancelled before it delivers it. With no derived cap of that kind (`derive=False`, an explicit cap, a turn or message limit, or a `TaskState` setter's per-kind check), a sample limit error that agent code catches and drops is not held. The next call any member, the controller, the verifier or the final step makes is refused with it, and that refusal is held. If no call follows, the swarm ends normally and Inspect's exit check records the limit when it is exceeded (guarantee 4), but not when it is reached exactly; `ended_by` is then empty, since the swarm saw no evidence.

### The ledger

The ledger's fields and version are unchanged; three of them change meaning:

- **`stop_reason`** can be `sample_limit`, when a sample limit began the swarm's stop, whether a held error or a derived cap began it. Default-budget and `derive=False` endings read the same. `swarm_cap` keeps its meaning: an explicit cap stopped the swarm, which returns normally unless a sample limit was held too.
- **`ended_by`** is `sample_limit:<type>` from the first error the swarm held, whatever followed it: a foreign error or a later cancellation does not replace it. With nothing held it is derived as today. It no longer means that a stop overran the reserve: whether the swarm stopped in order is read from `interrupted` and the members' statuses.
- **`interrupted`** is set only when a foreign error or an outside cancellation ended the swarm. Held limits alone, including one that ended the final step, leave it false, so `total_complete` can hold for a run that ended on a sample limit.

| Ending | `stop_reason` | `ended_by` | `interrupted` | The sample |
|---|---|---|---|---|
| A member's call reaches the sample's cost limit, under the default `Budget()` or `Budget(derive=False)` | `sample_limit` | `sample_limit:cost` | false | records its cost limit |
| An explicit cap and the sample's cost limit are reached by one call | `swarm_cap` | `sample_limit:cost` | false | records its cost limit |
| A sample turn limit is reached by a member's call | `sample_limit` | `sample_limit:turn` | false | records its turn limit |
| A controller's stop, then the sample's token limit in grace | `submitted` | `sample_limit:token` | false | records its token limit |
| A sample limit, then a member crashes in grace | `sample_limit` | `sample_limit:<type>` | true | records the crash |
| The sample's time limit cancels the swarm | as today | `sample_limit:time` | true | records its time limit |

### Derived caps without a reserve

- **Cost and tokens.** A cost or token cap left `None` under `derive=True` is derived as the sample's remaining limit at swarm start, `L - u`, with the sample node's metering type for tokens, and entered as a cap node as today. Its limit is what is reported and divided: the ledger's `caps`, the base that `split` divides into shares, and `swarm_budget()`. Its usage is its own metering, as today, which the ledger's `overshoot` and `swarm_budget()` read; it can differ from the sample's usage since start by rounding or a token formula's flooring.
- **A derived cap is reached when the sample's limit is.** A derived cost or token cap does not test its own usage against its limit: it is reached exactly when the sample's node of its kind is, judged by that node's usage and limit with the same comparison, before dispatch or after a call. A model call's `check_limits()` records the call in every node and then checks every node ([What Inspect guarantees a runtime](#what-inspect-guarantees-a-runtime)), so on every such check on which the sample's node raises, the cap raises too and calls its stop, whatever the metering, and on no other. The stop it calls is `sample_limit`, since what the cap tests is the sample's limit. In the same synchronous step it gives the runtime the sample's limit error to hold, built as the sample's node raises it (source the sample's node, its type, usage and limit), not the cap's own error: the runtime keeps it as held, first if nothing was held before, exactly as a holding site would. The stop's ending therefore never depends on the error being delivered: a stop the derived cap begins always ends by raising the sample's limit, unless a foreign error or an outside cancellation outranks it ([What the swarm raises](#what-the-swarm-raises)), and `ended_by` names it. No rounding or formula difference between the two nodes can leave the sample's limit reached by a model call with no stop begun, or stop the swarm below the sample's budget. A per-kind check from a `TaskState` setter stops at the sample's node and never reaches the cap; the error it raises is held where it arrives, as with no derived cap ([The stop](#the-stop)). Cost check: one test in the cap node, reading the sample node's public `usage` and `limit`, and the error and reason it passes to the runtime.
- **A swarm that starts with the sample's cost or token limit already reached.** With no reserve, a derived cost or token cap of zero or less means the sample's usage has reached its limit, which is not a configuration error: it is what a model call's pre-dispatch check would refuse. So instead of the `ValueError` it raises today, the swarm's start raises the sample's own limit error, the one that check raises (Inspect's `check_limits(raise_for_equal=True)`), before it enters any node or starts a member, and writes no record or ledger, as for any refusal at start. The error holds the sample's limit, so a holding site of an enclosing swarm holds it, and at top level the runner records the sample's limit. This covers any swarm started after the limit is reached, such as a nested one started in a member during grace or in a verifier during the final step: the start ends on the sample's limit, which the enclosing site holds, not on a crash; the refusal comes before the swarm registers anything with the sample. A derived time cap of zero or less is still refused with `ValueError`, its message unchanged.
- **Time.** A time cap left `None` is derived as today, `L * (1 - reserve) - u`, and stops the swarm with `swarm_time` through its timer.
- **Explicit caps** are unchanged: a cap node with the cap's stop. The warning for an explicit cap above the sample's remaining limit says that the sample's limit will then stop the swarm and refuse the final step's model calls.
- **`derive=False`** derives nothing, as today: no time cap, and no cost or token cap to report or to split. The sample's token, cost, turn and message limits are held as under `derive=True`, so they too stop the swarm in order before they are raised, with the stop beginning where the error is held ([The stop](#the-stop)).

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

These calls run with cost, token, turn and working limits suspended. A reached sample limit of those kinds does not refuse them and they never raise one, so they neither begin a held stop nor are stopped by it: one pending in a member during grace, or in a verifier during the final step, still calls its model. Grace bounds the member that makes it, and the hard stop cancels it. Their spend is in the sample's model usage, metered by no limit node of a suspended kind, and unattributed in the ledger, as today. The agent bridge still refuses new bridged requests and host-tool calls once it keeps a limit, suspended or not.

### Bridged members and nested swarms

- **Bridged members.** A bridged generation's sample limit reaches the member wrapper when the CLI exits, as every bridged limit does ([Bridged generations](swarm-limits.md#bridged-generations)), and is held there. Under a derived cap of the limit's kind, or an explicit cap the same call reaches, the cap's node has already begun the stop when the call's limit check reached the limit ([The stop](#the-stop)). Under a derived cap the limit is already held then, so a bridged agent cancelled before its CLI exits loses nothing. With no derived cap of that kind the accepted rare case is unchanged: a bridged agent cancelled before its CLI exits loses the kept limit from the swarm, and Inspect's exit check records it when it is exceeded.
- **Nested swarms.** A swarm running inside a member of another holds a sample limit, stops in order and raises it, including when the error also holds the outer swarm's cap or one of its levers, as under the outer swarm's default budget it does; one that starts after the limit is reached raises it at start ([Derived caps without a reserve](#derived-caps-without-a-reserve)). The error the outer member's wrapper receives holds the sample limit, so the outer swarm holds it too and stops in order; the outer swarm's derived cap has already begun its stop. Holding gives the inner swarm its own orderly stop, but it does not shield the inner swarm from its enclosing swarm's cancellation, which is unchanged: the outer hard stop cancels a swarm running in an outer member that is still running after grace. Such an inner swarm ends as on any outside cancellation, its grace and final step cut short and its ledger `interrupted`.

## Alternatives considered

**Keep the reserve.** No change, and the final step keeps room for model calls in the usual ending. But the swarm arm spends less than the arm it is compared with, the reserve covers overshoot only on a best-effort basis, and a sample limit still fails the swarm whenever the reserve is overrun or `derive=False` is set.

**Enter no node for a derived cost or token cap.** The sample's own node would be the stopping rule, with no special test in a cap node. But the derived number would need a second reporting path in `swarm_budget()`, the ledger's `caps` and `overshoot`, and shares, each measured from a snapshot of the sample's usage at start. And it would drop the cap's stop, which is what begins the stop when a bridged CLI has its limit reply but has not exited: without it, such a member runs on until its CLI exits or an outside timeout ends it.

**A derived cap that meters on its own, at `L - u`.** The cap node as it is today with the reserve set to zero. Most calls reach it and the sample's node together, but not all ([What Inspect guarantees a runtime](#what-inspect-guarantees-a-runtime) has two shapes): floating-point rounding, or a token formula that Inspect floors, can put the sample's node over its limit while the cap is not, so no stop begins for a bridged member, or put the cap over first, so the swarm stops below the sample's budget. Matching the sample's metering would need a second formula interpreter, and the rounding would remain. Taking the sample's own test removes both for every metering shape.

**Raise every held limit combined, grouped under a foreign error.** The raised error would list every limit reached during the stop, and a crash's traceback would carry the held limits too. But it needs Inspect's private `combined_limit_error()`, the runner records only a group's first leaf when that leaf is an error rather than a limit, and the combined error's first limit, chosen by entry order, could name a different limit from the ledger's `ended_by`, taken from the first held. Raising the first held error unchanged keeps the sample's record and the ledger in step; later limits are in the transcript as their own events.

**Hold a sample limit only when the error's other limits are the swarm's.** Either the limits the receiving site owns (`owns()`), or every limit entered inside the swarm (Inspect's `entered_inside()` with the runtime's scope marker, the rule `run(limits=...)` uses for its own). Both leave an error foreign whenever an outside limit crossed with the sample's, so that its owner can take it, but no owner can: `run()` claims only errors whose limits are all its own. The cost is real: under the default budget every sample cost or token error a nested swarm meets also holds the outer swarm's cap, so a nested swarm would never stop in order, and under `owns()` a member that runs subagents under their own limits would cancel the swarm at once. Holding any error with a sample limit is also one identity test instead of a scope test.

**Keep `swarm_cap` for a derived cap's stop.** Default-budget endings would read as they read today, but a derived cap now tests the sample's limit, so `swarm_cap` would mean two things (an explicit cap that returns normally, or the sample's limit raised), the member whose call spent the budget would read `sample_limit:cost` under a `swarm_cap` stop, and the same ending would read differently under `derive=False`.

**Hold the limit and return normally.** Later solvers would run, as after a `swarm_cap` stop today, but their model calls would be refused by the same limit. Inspect's exit check records a limit only when it is exceeded, so a limit reached exactly would leave the sample with no limit recorded. Re-raising is guarantee 3's contract, and it ends a swarm arm the way it ends a single-agent arm.

**Skip the final step when a limit is held.** Simpler to state, but it would also drop final steps that make no model call: an artifact task's final verdict, which is often a test suite in the sandbox, and a verifier that checks a format. Running the final step and holding its refusals keeps them, at the cost of a refused call, which is free.

**Hold only token, cost and turn limits.** These are the kinds guarantee 1 covers. A sample message limit reached in a member's own conversation also reaches the runtime as an error, and holding it gives the other members the same orderly stop; leaving it out would need a rule of its own for one kind.

**Let a held limit outrank a foreign error.** The sample would always show its limit, but a crash during the stop would be hidden behind it. Inspect ranks an error ahead of a limit where the two meet, and the swarm follows it.

**Derive the time cap from the grace period instead of a reserve.** A margin of `grace` plus a share for the final step would say directly what the time is for, but it ties two fields together and changes the time cap's value for every existing task. The reserve already does this job for time.

**Remove `reserve`, or default it to zero.** Either puts the derived time cap on the sample's deadline ([`Budget.reserve`](#budgetreserve)). Removing it would also make every logged `Budget` that names it fail validation on replay.

## Compatibility and migration

- **Default runs end on the sample's limit.** Under the default `Budget()`, a run that spends its budget now spends to the sample's cost or token limit instead of 95% of it, the sample records that limit (`EvalSample.limit`), and solvers after the swarm do not run, as for a single agent that reaches it. Scorers run as for any sample that ended on a limit. A task that relied on a later solver running after a budget ending sets an explicit cap below the sample's limit.
- **`Budget.reserve`** keeps its name, default and validation, so logged budgets replay and task identifiers are unchanged. A budget that set it now changes only its time cap. Splits under `derive=True` divide the whole remaining limit, so a member's share in the sweep of [Budget splits as a sweep axis](swarm-limits.md#budget-splits-as-a-sweep-axis) is `b`, not `b * (1 - reserve)`.
- **Member statuses** gain `sample_limit:<type>`, which replaces `errored` for a member whose error was held, and replaces `stopped` for members refused by the reached limit after the stop. Under default budgets it also replaces `swarm_cap` for the member whose call spent the budget, and for members refused after it. Members that today end `cancelled` when another member meets the sample's limit get grace first.
- **Stop reasons** gain `sample_limit`, which the operator's agent list shows as it shows the others (`_STOP_CATEGORIES` in `_operator.py`). Default-budget cost and token endings read `sample_limit` instead of `swarm_cap`; analysis that finds budget endings by `swarm_cap` adds `sample_limit`, as it must also handle the sample's recorded limit and the skipped later solvers those runs now have.
- **The ledger** keeps its version and fields; `stop_reason`, `ended_by` and `interrupted` change meaning as [The ledger](#the-ledger) says. Logs written before the change read the same. Analysis passes statuses and reasons through as strings, and the log viewer has no enumeration of them (checked in ts-mono).
- **`swarm_budget()`** and the ledger's `caps` report derived cost and token caps without the reserve. A derived cap is reached when the sample's limit is, not by its own metering, so under a token formula or with prior spend its `used` can end a little below or above its limit.
- **Errors that combine a sample limit with other limits.** A sample limit that crosses together with a limit a member's agent entered, a caller's limit or an outer swarm's node is now held, and the raised error still carries every limit in it. A nested swarm now stops in order on such an error instead of cancelling its members.
- **A swarm started after the sample's cost or token limit is reached** under derived caps raises the sample's limit error instead of a `ValueError`, so the sample records its limit rather than an error.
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

1. **Hold sample limits.** The held-error predicate beside `owns()`, an identity test over the error's limits; holding at the member wrapper, the background owner, the controller and the verifier, and a new catch in the final step (`synthesize_answer()` re-raises every limit error today); the runtime's first held error and `stop("sample_limit")`; the `sample_limit:<type>` status and `sample_limit` stop reason, including `MemberHandle.status`'s docstring and the operator's stop categories; raising the first held error after the ledger when nothing else ended the swarm; `ended_by` and `interrupted` as [The ledger](#the-ledger) gives them. Docs: the status table and Limits in `docs/members.qmd`, `stop_reason`, `ended_by` and `interrupted` in `docs/analysis.qmd`, the `derive=False` text in `docs/budget.qmd`, and the bridged case in `docs/restrictions.qmd`. Files: `src/inspect_swarm/_background.py`, `_member.py`, `_controller/_control.py`, `_final.py`, `_ledger.py`, `_operator.py`, `tests/test_swarm_limits.py`, `tests/test_budget.py`, those docs. This step changes nothing for runs whose derived caps stop them first, so it can land alone.
2. **Derive cost and token caps without a reserve.** Derived cost and token caps at the sample's remaining limit, reached by the sample node's test, with a stop labelled `sample_limit` that hands the runtime the sample's limit error to hold; `reserve` applied to the derived time cap only, with `Budget`'s and `reserve`'s docstrings and the start-time behaviour (the sample's limit error raised for a reached sample cost or token limit in place of the derived-cap refusal, and the explicit-cap warning, which now says the sample's limit will refuse the final step's model calls). Docs: `docs/budget.qmd` (overview, field table, No derived caps, sweeps), `docs/index.qmd` and `docs/analysis.qmd`'s example. Files: `src/inspect_swarm/_budget.py`, `_swarm.py` (where the cap nodes are built), `tests/test_budget.py`, `tests/test_swarm_limits.py`, those docs. After step 1, since without holding every derived budget ending would fail the swarm.
3. **The designs, as built.** [swarm-limits.md](swarm-limits.md): the Overview, Deriving caps, Stopping, Exhaustion and errors, The final step and the reserve (which becomes The final step), Budget splits as a sweep axis, the Sample limit overrides passage under Interactions (a retune now moves the derived stop itself, while the reported cap keeps its start value) and open question 1. [swarm-api.md](swarm-api.md): the statuses and stop reasons, which gain `sample_limit:<type>` and `sample_limit`, and the Stopping and Errors and outer stops contract under Controllers, which today calls a sample limit a foreign error that cancels the other members at once. [swarm.md](swarm.md): the Reserve, Exhaustion and Provisional answer bullets. The passages that name the reserve or the old ending in [swarm-overview.md](swarm-overview.md), [swarm-scoring.md](swarm-scoring.md#the-provisional-answer-and-finalisation), [swarm-orbit.md](swarm-orbit.md#s4-a-budget-that-sets-no-caps-of-its-own), [swarm-sandbox-isolation.md](swarm-sandbox-isolation.md), [swarm-background-members.md](swarm-background-members.md) and [swarm-lean-open-problems.md](swarm-lean-open-problems.md), and the anchors [swarm-implementation-plan.md](swarm-implementation-plan.md) links. With step 2 or right after it.

## Open questions

None. The task asked for the choices above to be settled here; each is recorded in Design with the reason, and the losing options are under [Alternatives considered](#alternatives-considered).

## Not this design

- **Holding a limit that is not the sample's when it is reached alone.** A caller's `run(swarm(...), limits=[token_limit(n)])` limit, or an outer swarm's cap or closed lever met by a swarm nested in one of its members, reached without the sample's limit, stays foreign: it cancels the swarm's members at once. Holding it too would give them the orderly stop.
- **A warning for a model-calling final step under a derived budget.** A chain that ends with `synthesize` under derived cost or token caps does not synthesize when the run ends on its budget, unless the model cache answers the call. The swarm could warn at start; whether the warning would be noise for runs that usually end by submission is open.
- **An early stop for a bridged member's sample limit with no derived cap.** Under `derive=False`, with an explicit cap the sample's limit is reached before (which the swarm already warns about at start), or for a sample turn or message limit, a bridged CLI that keeps running after its limit reply begins the stop only when it exits, or when another member's refused call is held. The swarm's meter nodes, which every swarm enters and which set no limit, could take the derived cap's test and begin a `sample_limit` stop at once; that changes ORBIT's `derive=False` runs and explicit caps, which this design leaves as they are.
- **An owner for callback background work.** Background work started by the controller, the verifier or the final step goes to the target it inherits: the sample's task group at top level, an outer member's owner when nested ([Background work](#background-work)).
