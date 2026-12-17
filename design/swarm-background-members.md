# Inspect Swarm: background deepagent members

## Overview

Each member's background work belongs to that member, and the member ends when that work has finished or been stopped. Work a member's agent starts with `background()`, such as the subagents of `deepagent(background=...)`, runs alongside the member and spends against its limits and share. When the member's own agent returns, its lever closes, so the next model call its background work makes that is checked against the lever is refused; the work gets the swarm's grace period to finish what it has in flight, and whatever is left is then cancelled and its cleanup awaited. Only then does the member end: its status, its output and its time are recorded at that one moment, and the member's lever has metered its background work's usage, which the ledger counts as the member's, with the calls it observes in the member's spans. The swarm's stop reaches background work the same way.

Two pieces make this work. inspect_ai has a private hook, `background_target`, that says where `background()` starts work; when nothing sets it, `background()` works as it always has, in the sample's task group while that group is live. The member wrapper sets it, for each member, to an *owner* that lives in inspect_swarm. The owner runs the member's background tasks. A task whose whole error is the member's own (its limits, the swarm's caps or a stop of itself) ends alone, without cancelling its siblings or the member's agent; every other error that leaves a task is handled by the limits design's one classification rule, which every site follows. deepagent's background subagents start through `background()`, so they land in their member's owner whatever wraps the deepagent.

## Where it lives

The owner (`MemberBackground`, its task wrapper `_run()`, and the error helpers `owns()`, `take_held()` and `self_stop()` it shares with the member wrapper) is in [`_background.py`](../src/inspect_swarm/_background.py). Entering the owner, the refusal of background work a factory starts, the drain (`_drain()`) and the run record's `MemberOutcome` are in `run_member()` and `_run_member()` in [`_member.py`](../src/inspect_swarm/_member.py), whose `member()` docstring states the contract to users. The member's end, the stop, grace and the hard stop are `SwarmRun._end()`, `stop()`, `_supervise()` and `_grace_now()` in [`_control.py`](../src/inspect_swarm/_controller/_control.py). The ledger's `background_started` and `background_cancelled` and the completeness rule are in [`_ledger.py`](../src/inspect_swarm/_ledger.py). In inspect_ai: `background_target` and `BackgroundTarget` in the private module `inspect_ai.util._background`, and `BackgroundRegistry.owned_task_group()` and `_dispatch_background()` in `inspect_ai.agent._deepagent.agent_tool`.

The user docs are [Members, Background work](../docs/members.qmd#background-work) and [Members, How a member ends](../docs/members.qmd#how-a-member-ends); the ledger fields are in [Analysis, The ledger](../docs/analysis.qmd#the-ledger). The limits this design plugs into, the classification of errors at each site and the stop procedure, are [swarm-limits.md](swarm-limits.md).

## Why

Both of Epoch's LeanOpenProblems configs run `deepagent(background=64)` members ([swarm-lean-open-problems.md Recommendation 3](swarm-lean-open-problems.md#3-m2-background-deepagent-members)). Without background members a port has to run `deepagent()` synchronously, so each subagent call blocks its member until the subagent finishes, which changes the experiment.

Where `background()` starts work is what makes this hard. In plain Inspect, while the sample runs, it starts the task in the sample's task group. The task copies its caller's context (its limits, its identity, its tool state) but is not in the member's task tree, so nothing the swarm controls can stop it, wait for it or catch its errors:

- **Children would outlive their member.** deepagent does not wait for its children when it returns ("abandon on parent exit", in inspect_ai's own design). Most swarm members do not end by collecting their children: they are stopped by the swarm's soft stop, a cap, the time cap, or their own share or limits, and a stopped agent returns at its next model call. Children left in the sample's task group would run on, spending against the member's limits after the member was reported ended, and the swarm's grace period and hard stop would never reach them.
- **Their limit errors would reach the sample.** A child that reached one of its member's limits or a swarm cap would raise into the sample's task group, which records the error as the sample's limit and ends the sample. Closing a member's lever is how the swarm stops a member, so the first child it refused would end the whole sample.

Plain Inspect does not meet these problems: there a deepagent is normally the solver's last step, so sample teardown cancels the leftover children at once, and a limit a child reaches is usually the sample's own.

Owning the children is not enough on its own; how they are stopped matters too. A model call cancelled in flight records no usage ([swarm-limits.md What the nodes record](swarm-limits.md#what-the-nodes-record)). In Epoch's configs the children do most of the work, so at any stop most of a member's calls in flight are its children's. If children were cancelled as soon as the member ended, or if the first child the closed lever refused cancelled its siblings, those calls would go unrecorded. So children get the same soft stop members get: a child whose error is wholly its member's limits or the swarm's caps ends alone, and children get the grace period before they are cancelled.

Waiting also matters for what is scored. Many tasks are scored on the environment (SWE-bench-style repositories, shared artifacts, Epoch's end-of-sample re-check of the workspaces). Waiting rather than cancelling mid-call makes it less likely that a member's tool calls are cut mid-way. It cannot promise that each tool operation completed or never started: a child stopped by `agent_cancel` can be inside a tool, and calls cut at the grace deadline show only as cancellations, so a scorer cannot infer an intact environment from the ledger.

## Goals and non-goals

Goals:

- A private seam in inspect_ai through which a caller decides where `background()` starts work, used by deepagent's dispatch, with no change for any caller that does not set it.
- An owner in inspect_swarm, one per member, as that seam's target: its lifetime, cancellation, drain, error handling and counts.
- Draining it before the member ends and at the swarm's stop, with one end time per member.
- How the ledger, member statuses, stop reasons, member limits and the swarm budget count background work, and how a background `general()` child reaches the shared-memory channel.

Non-goals:

- Public API in inspect_ai. The seam is private and inspect_swarm reaches into it, as it reaches into inspect_ai's private limit classes (decision: Ransom, 2026-10-16: "I'm not worried about the public API surface - I think this should just be private if needed in inspect and swarm can reach into internal private methods").
- Changing deepagent outside the swarm. In plain Inspect a limit error that escapes a background child (any limit of a subagent with no limits of its own, or one outside the subagent's limits) still ends the sample, and children are still abandoned when the deepagent returns while the sample's task group is live. Ransom chose to leave both as they are until customers ask (decision: Ransom, 2026-10-16: "We'll do if we receive customer feedback").
- Changing what deepagent's children do or how its lifecycle tools report them: statuses, the `AGENT-N` handles, `max_background` and the reminder hook stay as they are.
- Owning work started outside `background()`: raw `asyncio` tasks, inspect_ai's internal `run_in_background()` (eval-level machinery), processes left running in a sandbox. [Security](#security) says what this leaves open.
- An owner for background work the controller, the verifier or the final step starts ([Not this design](#not-this-design)).

## The inspect_ai seam

`background_target` is a private `ContextVar` holding a `BackgroundTarget`, an object with `start_soon()`; it is not exported from `inspect_ai.util` or documented. The guarantees the swarm relies on, which inspect_ai's own tests hold:

- **`background()` uses the target when one is set**, so the target, not the sample, owns the work; unset, `background()` behaves as it always has.
- **deepagent steps aside.** While a target is set, deepagent's registry opens no task group of its own, so each child is started through `background()` and lands in the target, a nested deepagent's children included. A dispatch made under a target other than the one set when the deepagent started is refused with a `ToolError`.
- **A target must propagate** the `LimitExceededError`, `TerminateSampleError` and `ModelRefusalError` the work re-raises, so the sample still enforces them unless the target's owner takes them.
- **A child's unhandled failures reach the owner.** deepagent runs each child under the subagent's own limits when it has any; when that scope catches the child's whole limit error, the child completes with a "Subagent ... stopped" result and nothing reaches the owner. It absorbs the child's own `agent_cancel`. Other errors propagate to the owner; how deepagent records them on the child's future, and what becomes of a cancellation among them, is `_run_background()`'s in `inspect_ai.agent._deepagent.agent_tool` and its tests'.

The seam and deepagent's dispatch are in `inspect_ai.util._background` and `inspect_ai.agent._deepagent.agent_tool`.

## The owner

`MemberBackground` is the target of `background_target` while its member runs, entered once per member run. It counts the tasks started in it and those a cancellation ended, and can wait until none is running, tasks started while waiting included.

- **Leaving the owner** cancels its tasks and waits for their cleanup, so their `finally` blocks and cancellation handlers run before the member goes on. The shape of what leaves the block, when tasks failed or a cancellation reached it, is `MemberBackground.__aexit__`'s and `tests/test_background.py`'s.
- **No deadline on exit.** A task's cancellation cleanup is bounded only by the task's own code, as in any AnyIO task group: a deadline would leave work running outside any structure, which is what the owner exists to prevent. How long tasks keep working before cancellation is bounded by the drain. A task that shields its cleanup holds the member's end until the cleanup ends, as a bridged agent's shielded proxy shutdown holds the swarm's hard stop.
- **Starting a task** is refused with `RuntimeError` once the owner has ended, so a context saved inside the member and used later cannot start work nothing owns, and while the member is held at a turn boundary, unless the hold is the operator's withdrawable pause, which starting work withdraws ([swarm-turn-seam.md The member's gate](swarm-turn-seam.md#the-members-gate)).
- **Counting cancellations.** A task is counted as cancelled once when a cancellation ends it, whichever scope cancelled it (the owner's exit after the drain or a foreign error, or the hard stop). A child that deepagent's `agent_cancel` stopped is not counted, since that cancellation is absorbed and the child returns normally.

### How a task ends

A task that returns, or that is cancelled, has not failed. An error a task raises is classified by the owner, a site of its own, by the one rule every site follows ([swarm-limits.md Exhaustion and errors](swarm-limits.md#exhaustion-and-errors), Classification; `owns()`, `take_held()` and `MemberBackground._run()` in `_background.py`, covered by `tests/test_background.py` and `tests/test_background_members.py`). What is specific to background work is containment: under that rule, a task whose whole error is the member's own ends alone, and the member's agent and the other tasks continue.

Why a child's own limit ends only that child: the swarm stops members by limits (the lever at a soft stop and at the drain, a reached testing cap, a member limit). If the first child refused by the lever cancelled its siblings, every stop and every member end would turn the member's other calls in flight into unrecorded spend.

Which errors are the member's own is decided for the whole error, as Classification says, never limit by limit here. Limits that bound more than the member (a caller's, an outer swarm's) are not the member's, and neither is a limit the member's own agent code enters around part of its work (a custom agent wrapping a nested deepagent in its own `token_limit`), although it bounds less than the member; no member in use enters one ([Not this design](#not-this-design)).

The member's agent meets the same shared nodes: token and cost nodes count the usage of every call in the member, and turn nodes its generations, so a member limit or testing cap a child's calls reach also refuses the agent's later dispatches checked against it ([swarm-limits.md Each limit kind](swarm-limits.md#each-limit-kind)). A message limit is different: it checks the conversation of the loop that calls, with no shared counter, so a child whose longer conversation reaches its active message limit, the member's unless it entered its own, ends alone and the member's agent can go on, as with a synchronous subagent.

### Limit errors inside tool calls

Whether a limit error raised inside a tool call leaves the call, and which of a tool stage's errors is selected when it raises several, is Inspect's ([limit-handling.md, Ownership](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/design/limit-handling.md#ownership)). An error that leaves the call is raised in the child that made it, which can catch it; an error that leaves the child reaches the owner. Background work started inside a tool is not the tool call's: it goes to the target it inherits, which inside a member is the member's owner.

### Cap notification at the cap node

A testing cap begins the swarm's stop from inside the check that finds it reached, before its error reaches any site and whatever then becomes of that error ([swarm-limits.md Stopping](swarm-limits.md#stopping), Triggers). That is what makes containment safe: the owner can end the child that raised it before the member wrapper sees anything, while the member's agent may be waiting in `agent_wait(mode="all")` on its other children, so the stop cannot depend on the wrapper.

A nested swarm's controller has no owner of its own: background work it starts inherits the owner of the outer member the nested swarm runs in, which classifies its errors as it does any of that member's tasks ([How a task ends](#how-a-task-ends); [swarm-limits.md Exhaustion and errors](swarm-limits.md#exhaustion-and-errors), Classification, says which nested-swarm nodes an error may hold and stay the member's). At top level, background work a controller starts goes to the sample's task group while it is live ([Not this design](#not-this-design)).

## Entering the owner

The member wrapper enters the owner inside the member's tool-state scope, sandbox scopes, cancel scope and limit scope, and enters the member's nodes inside the owner:

- **Inside the member's scopes**, so the hard stop cancels the children with the member, and children keep the member's tool state, sandboxes and identity.
- **Outside the member's nodes**, so the owner's task group is outside the cancel scope of the member's time limit: that limit cancels the member's agent only, and the drain then gives the children the grace period.
- **One owner per member, every member.** A member with no background work pays a `ContextVar` set and an empty task group. A bridged member has one too: its nodes raise as a native member's do, so any background work it starts is drained and stopped the same way.
- **Background work is started by the agent, not while it is built.** A factory-form member's agent is built inside the owner, but before the member's nodes are entered and its span opens. A task started then would keep the caps but not the member's lever, share or limits, and no member span, so the drain could not stop its next call and the member's call counts would miss it. No builder in use does this (deepagent, `react()` and Epoch's builder start background work only from the running agent), so the wrapper refuses it: when the owner has started any task once the agent is built, it raises a `RuntimeError` naming the member and saying that background work must be started by the agent when it runs. The error is foreign, so the member is `errored` and the swarm fails, as for any factory error; the owner's exit cancels the task.
- **Which state survives.** The wrapper runs the agent on the `AgentState` the runtime keeps for the member, as `as_solver()` does, and keeps a reference to the state the agent returned on the run record (`MemberOutcome`) before the drain, which can raise; a self-stop or another raise keeps the loop's state at its last boundary instead. A provisional status is taken from the agent's ending before the drain, but the member's output is read from that kept state when the member ends, after the drain and any reaping, so for a one-shot member, background work that changes that state during the drain changes the output ([swarm-scoring.md Terms](swarm-scoring.md#terms)); a persistent member that ends `submitted` is given its latest answer as its output.
- **The drain runs only when the agent's ending leaves nothing to raise** ([swarm-limits.md Exhaustion and errors](swarm-limits.md#exhaustion-and-errors), Classification); otherwise the owner's exit cancels the children. The background counts are copied to the run record after the owner's exit, on every path.

## The drain at member end

When the member's agent has returned, normally or with nothing left to raise once its error is classified (a held sample limit included), the wrapper drains the owner before the member ends:

1. **Close the lever** with the reason `member_ended`; a stop that already closed it keeps its reason. From then on a check that reaches the closed lever refuses the child's call, before dispatch or after its usage is recorded, while a call past its last check returns normally ([swarm-limits.md Swarm nodes](swarm-limits.md#swarm-nodes), the lever); the lever's own entry in the refusal names the reason it was closed with ("Stopped by the swarm: member_ended" when the drain closed it first, else the reason of the stop or end request that did), though another limit the same check found can come first in the error. Which calls the lever reaches, and the one it cannot (a call made with both token and cost metering suspended, as approval and review calls are), is the closed-lever rule ([swarm-limits.md Swarm nodes](swarm-limits.md#swarm-nodes), the lever). The member's `swarm_wait` waits end, and later ones return at once.
2. **Wait** for the owner's tasks for up to the effective grace ([swarm-limits.md Stopping](swarm-limits.md#stopping), Grace; [Budgets](../docs/budget.qmd#overview) for users). Children have that long to finish their calls and tool calls in flight; each ends as the owner's classification of its error gives.
3. **Leave the owner**, which cancels the children still running and awaits their cleanup. The member then ends.

With `Budget.grace=0` the wait times out at once, so cancellation is requested at member end, and the children's cleanup is still awaited. There is no separate drain setting: `Budget.grace` already means how long work in flight gets to finish once it may not start more, and the drain is that rule applied to one member.

**What the drain can change.** The wrapper takes a provisional status from its agent's ending before the drain; the status published when the member ends is the member-ending rule's ([swarm-limits.md Stopping](swarm-limits.md#stopping), The member's ending), and what happens during the drain can change it. An end request made during the drain (`MemberHandle.end()`) turns an `unsubmitted` ending into `stopped` and keeps a submission the agent returned (decision: Ransom, 2026-11-04; [swarm-turn-seam.md Ending a member from outside the chain](swarm-turn-seam.md#ending-a-member-from-outside-the-chain)), and the never-reached rule is checked again after the drain, for a boundary callback registered during it ([swarm-turn-seam.md Supported members](swarm-turn-seam.md#supported-members)). An error or cancellation during the drain is classified where it leaves ([How a task ends](#how-a-task-ends)), and the status it leaves the member is `run_member()`'s in `_member.py`, covered by `tests/test_background_members.py`.

Why stop the children at member end at all: the swarm owns and drains all of a member's work ([swarm.md Goals](swarm.md#goals)). A member's children work on the member's attempt; once it has submitted or been stopped, new work by them serves nothing the swarm records, so the drain refuses their new calls and lets work in flight finish. Epoch's members leave theirs running until the solver ends, which the Lean analysis lists as a cost they pay ([swarm-lean-open-problems.md Not this design](swarm-lean-open-problems.md#not-this-design)).

## At the swarm's stop

The drain composes with the stop procedure ([swarm-limits.md Stopping](swarm-limits.md#stopping)) without anything of its own:

- **Soft stop.** `stop()` closes the levers of running and idle members ([swarm-limits.md Stopping](swarm-limits.md#stopping)). A draining member's lever is closed already, so it keeps the reason it was closed with. In a member whose agent is still running, the agent and its children meet the closed lever at their next checks against it, and each ends as its site's classification gives ([How a task ends](#how-a-task-ends); [Entering the owner](#entering-the-owner)).
- **Grace.** The swarm waits for live members, and a draining member is live, so the swarm's grace covers its children. A member's drain and the swarm's grace run side by side: a drain that began before the stop may end first, and one still running when the swarm's grace ends is cut short by the hard stop. An `end()` request made while the member drains starts no grace timer of its own, since the drain already has one.
- **Hard stop.** The swarm requests cancellation of the scope of every member whose agent or background work has not finished, and awaits their cleanup. The owner is inside that scope, so its children are cancelled with the member's agent or its drain, and counted in `background_cancelled` as [The owner](#the-owner), Counting cancellations, says.
- **Time cap.** It stops the swarm through the same soft stop.
- **A testing cap reached in a child** begins the swarm's stop at the cap node whatever the member's agent is doing: running, blocked in `agent_wait` on a sibling in a long tool call, or draining ([Cap notification at the cap node](#cap-notification-at-the-cap-node)). Containment ([How a task ends](#how-a-task-ends)) lets the siblings' calls in flight have the grace to finish. Without containment, the first child to call the model after the cap was reached would cancel every sibling's call in flight at the moment the whole swarm is being soft-stopped.

## Statuses, ended, and the record

**One end time per member.** A member ends when its drain has ended and, under users isolation, once a bounded attempt to reap its leftover processes has returned. A reap that left survivors, timed out or failed does not delay the end further: it is recorded, and the result record's `isolation_incomplete` is set ([swarm-sandbox-isolation.md Processes a member leaves running](swarm-sandbox-isolation.md#processes-a-member-leaves-running)). Until then the member is live: its `MemberHandle.state` is `running`, or `ending` for a persistent member whose ending began while it was idle or whose hold after an answer was refused. Then the runtime records its state `ended`, its status and its swarm time, writes its `member_result` evidence event, keeps its output and settles the provisional answer, all at once; its `MemberEnded` is queued as the member-ending rule says ([swarm-limits.md Stopping](swarm-limits.md#stopping), The member's ending). The result record, which holds every member's result, is written once, when the swarm ends ([swarm-result-record.md When it is written](swarm-result-record.md#when-it-is-written)). There is no earlier, separate decision point (decision: Ransom, 2026-10-16: "it doesn't make sense to charge them for work but not be able to include that in the answer"). So:

- A member reported `ended` has no background work left running.
- `events()` ends, and `leaderless` returns `all_done`, only when no member is live, so never while children still spend. For a one-shot member, `leaderless`'s stop at the first submission comes at its `MemberEnded`, after its drain.
- A one-shot member's `MemberResult.time` is the swarm time it ended, after its drain, and `first`, which takes the submission with the earliest swarm time, uses it. A persistent member's answers carry their own times, whether or not a `MemberIdle` reported them ([swarm-scoring.md The final-answer chain](swarm-scoring.md#the-final-answer-chain)). A member's steps are its whole ledger line, drain included.

**Accepted cost.** A controller hears of a member's end later by the length of its drain: usually one call in flight, at most the effective grace plus the cancelled children's cleanup, which has no deadline. A controller like Epoch's `until_proved` therefore stops the other members that much later, and they spend that time. A one-shot member that submitted first but drained longer can end after one that submitted later, and `first` then selects the later one. `Budget.grace=0` shortens both costs to the cleanup time, at the price of the calls and tool calls in flight.

**Stop reasons** are the swarm's own; nothing a child does is a reason of its own. The first stop sets the reason ([swarm-limits.md Sample limits are held](swarm-limits.md#sample-limits-are-held), Which reason).

**Holding the member at a turn boundary.** The turn seam refuses a hold while the member's background work runs, and `on_boundary()` refuses a `deepagent()` with background dispatch outright; a persistent member's agent cannot have background dispatch ([swarm-turn-seam.md Supported members](swarm-turn-seam.md#supported-members); [swarm-persistent-members.md Which agents can persist](swarm-persistent-members.md#which-agents-can-persist)).

## Budget, member limits and the ledger

Children run in the member's context, so they inherit the member's token, cost and turn nodes and the swarm's caps; a message limit is checked only at the active leaf, which a child's own limits can replace:

- **Swarm caps and the member's share** meter children's calls. Overshoot past a testing cap or a share is bounded as for any caller ([swarm-limits.md Overshoot and connection slots](swarm-limits.md#overshoot-and-connection-slots)); children's calls are admitted like any caller's, so with 64 children one member can have many in flight.
- **Member limits.** Token, cost and turn limits are member-wide: children's usage and generations count towards them, and once one is reached it refuses the member's agent's later dispatches checked against it too. A member message limit is a child's active message limit until the child enters its own, and then bounds only the child's own conversation, so a child that reaches it ends alone ([How a task ends](#how-a-task-ends); [swarm-limits.md Each limit kind](swarm-limits.md#each-limit-kind)). A member time limit bounds the member's agent only: its scope does not cover the owner's task group, so it cancels the agent, and the drain then gives the children the grace period before their cancellation, whose cleanup is awaited.
- **The lever** records children's usage as it records the member's own calls, so the member's ledger line includes their spend, except what a suspended tree did not record (approval and review calls, or a call under a suspended token or cost tree), which the ledger leaves unattributed ([swarm-limits.md The ledger](swarm-limits.md#the-ledger)). A child's span is a descendant of the member's span, so the member's call counts include the children's model events the ledger observes ([swarm-limits.md The ledger](swarm-limits.md#the-ledger)).

The ledger's `MemberLedger` has two counts from the member's owner: `background_started`, every task `background()` started anywhere in the member, nested deepagents' children included, and `background_cancelled`, those ended by a cancellation (the drain's end, a foreign error or the hard stop). `total_complete` requires `background_cancelled == 0` for every member, for the same reason it requires no member `cancelled`: a cancelled loop may have had work in flight that left no trace. A child's cancellation says nothing by itself about its calls: they are counted by the ledger's call rules, from the events it observes, as anywhere ([swarm-limits.md The ledger](swarm-limits.md#the-ledger)). A child the model stopped with `agent_cancel` is its own decision and is not counted in `background_cancelled`. The swarm adds no event of its own for children; their spans are the evidence of which ran.

## Accepted members

`member()` accepts `deepagent(background=True)`, `deepagent(background=64)` and `member(deepagent, args={"background": 64})`, and any agent, wrapped or custom, that calls `background()` while it runs: the owner catches them all, so nothing depends on reading registry parameters. A factory that calls `background()` while building its agent is refused when the member starts ([Entering the owner](#entering-the-owner)). `member()`'s docstring and [Members, Background work](../docs/members.qmd#background-work) give users the contract.

## The shared-memory channel

A background `general()` child reaches the board exactly as a synchronous one does ([swarm-memory-channel.md Descendants](swarm-memory-channel.md#descendants)):

- It inherits the member `ContextVar` at dispatch, so it acts as the member: its writes are records whose `sender` is the member, with its own agent span as `sender_span_id`, and their communication evidence marks them `nested: true`.
- deepagent hands `general()` the parent's tools, `swarm_tools()` included. The child resolves them in its own agent channel, which is not the member's bound loop, so it gets the member-reach `shared_memory` tool and not the loop-reach tools.
- It shares the member's `rate`, so one member's 64 children cannot multiply its write volume.
- **Board access follows the member's `running` state.** While the member is `running`, its drain included, the bus accepts the views and writes of a child finishing a tool call; once a swarm stop begins, writes are refused and views still work while the member is running ([swarm-memory-channel.md Descendants](swarm-memory-channel.md#descendants); [Storm controls and truncation](swarm-memory-channel.md#storm-controls-and-truncation)). A persistent member that drains in `ending` ([Statuses, ended, and the record](#statuses-ended-and-the-record)) is not running, so the board refuses its children's views and writes, telling them the member has ended. A child never writes after its member has ended, because the owner has ended it by then.

## Decisions

- 2026-10-16: the seam in inspect_ai is private, and the owner, with every rule it holds, is swarm code ("owner in the swarm - yes").
- 2026-10-16: deepagent outside the swarm keeps its abandon-on-exit lifetime and its scoped-limit behaviour until customers ask.
- 2026-10-16: one end time per member, after its drain; no separate decision point at the agent's return.
- 2026-11-04: an end request made during the drain ends an unsubmitted member `stopped` and keeps a returned submission.

## Alternatives considered

- **A public owner in inspect_ai** (`background_owner(contain=, on_limit=)`). It would let other callers own background work, but none needs it, and every rule it holds (which limits are contained, how long the drain waits, what is counted) is the swarm's. Rejected for the private seam (decision: Ransom, 2026-10-16).
- **No inspect_ai change: redirect from the swarm.** Neither redirect works per member: `sample.tg` is one attribute shared by every member, and deepagent's registry is created inside each deepagent call. The seam is the smallest per-context hook.
- **An owner with plain task-group semantics**, where any error from a task cancels the block. Simplest, and what `owned_task_group()` does, but the first child the closed lever refused would cancel every sibling's call in flight, so every stop and every member end would turn a member's in-flight children into unknown spend.
- **Contain every limit error in the owner**, the sample's too, without telling the runtime. An unwatched sample limit (a turn limit, or a sample message limit a child's own conversation reaches) would then stop only that child, and the swarm would stop only when the member's agent met the limit or the member ended. The owner hands sample-limit leaves to the runtime instead.
- **Containment in deepagent.** `_run_background()` does not know which limits are the member's, and custom agents that call `background()` would not get it.
- **Notify caps from the owner.** It misses a cap error that never ends the child on its own: Inspect can select another error of the child's tool stage, or the child's code can catch it. The cap node's own notification covers these, bridged members included.
- **Cancel children at member end, with no grace.** This is the design with `Budget.grace=0`. As the default it would lose every call in flight at each member's end and cut children's tool calls mid-way in environments the scorer reads.
- **Let children run until the swarm stops.** It keeps spending on attempts that have already ended, makes `all_done` wait on children doing nothing the swarm records, and leaves a member's spend open until the end.
- **Publish the result at the agent's return and drain after.** Controllers would hear sooner, but the member would be charged for work that could not be part of its answer, and the split needed a second liveness state and rules for a decided submission that met a foreign error in its drain (decision: Ransom, 2026-10-16).
- **Wait for children without closing the lever**, up to a deadline. Children would keep starting new calls, so the drain would last the deadline every time.
- **Owning `asyncio` tasks and `run_in_background()` too.** No member uses them, and `run_in_background()` serves eval-level machinery that must outlive any sample.

## Compatibility and migration

- **inspect_ai, with the seam unset: no change.** Every caller of `background()` outside a member (solver-level workers, inspect_ranges' poller, deepagent in solvers and scorers) runs with it unset and keeps its behaviour: work starts in the sample's task group while that group is live; once it has ended, a direct `background()` refuses with `RuntimeError` and deepagent owns a task group of its own, which cancels and awaits its children when the deepagent returns. `background_target` and `BackgroundTarget` are private names in a private module; no log, schema, event or viewer type changes.
- **inspect_swarm.** `MemberLedger` has `background_started` and `background_cancelled`, defaulting to 0 under the ledger's `version: 1`, so ledgers written without them load. `MemberHandle.state`, `status`, `MemberResult` and `MemberEnded` mean that the member has ended, which for a member with background work is after its drain. The owner imports `background_target`, a private name, as `_budget.py` subclasses inspect_ai's private limit classes; the seam tests ([Tests](#tests)) catch a change to it.
- **Epoch's port.** Their builder keeps `background=64`, and their member wrapper needs no change, because the owner does not depend on recognising deepagent.

## Security

- **Model output decides how much background work there is.** A member's model chooses when to dispatch children and what they do. Each deepagent registry limits its own running children to its `max_background`, but nested deepagents and direct `background()` calls can add more tasks under one member. The owner bounds their lifetime to the member's, the lever and caps bound their spend, and the effective grace bounds how long they continue normal work before cancellation. Shielded cleanup can delay the member's end, since leaving the owner waits for every task.
- **A model cannot make work outlive its member through `background()`.** The target is a `ContextVar` in the member's task tree. No tool or model output names a target, and a child cannot reach another member's owner, since member tasks are siblings started from the runtime's saved context.
- **What escapes the owner.** Raw `asyncio` tasks started by agent or tool code, and processes a model leaves running in the sandbox (`nohup`, `&`), are not owned. Agent and tool code is the eval author's, trusted as in any Inspect eval; a sandbox process can keep changing a shared or per-member sandbox after its member ended ([swarm-lean-open-problems.md](swarm-lean-open-problems.md#8-after-m2-per-member-sandboxes-in-the-scoring-contract) notes this for scoring). Users isolation tries, within a bound, to reap a member's leftover processes before it ends, and records when it could not; what that leaves for scoring is [swarm-sandbox-isolation.md Processes a member leaves running](swarm-sandbox-isolation.md#processes-a-member-leaves-running). `member()` documents what is not stopped.
- **Exception text** from children, which can contain model-influenced strings, is raised for foreign errors, as in plain Inspect. `background()`'s wrapper logs an ordinary failure's text; it does not log a bare limit, termination or model-refusal error, or a group holding a cancellation, which still propagate. The owner's and the wrapper's own `RuntimeError` messages contain no input beyond the member's name.
- **The cap notification** runs `stop()` inside a model call's limit check. `stop()` is synchronous and takes no input from model output.
- **The shared-memory channel** gains no new writer: background children are the member's descendants ([swarm-memory-channel.md Security](swarm-memory-channel.md#security)), and the owner guarantees that none writes after its member ended.

## Tests

All run on mock models, with no model service or Docker (a tokenizer such as `o200k_base` is fetched once unless cached); async tests run on asyncio and trio by default through `tests/conftest.py`: the owner on its own (entering and leaving, counts, the classification of each error shape, refusals) in `tests/test_background.py`; background members in a swarm (the drain and its outcomes, the stop, grace and hard stop, member time limits, caps, member and sample limits reached in a child, the construction refusal, isolation between members, background children's waits on the swarm's channels) in `tests/test_background_members.py`, with a child's board read during the drain in `tests/test_metrics.py` and classification at the other sites in `tests/test_swarm_limits.py`; acceptance of background members in `tests/test_member.py`; and children's tool state in `tests/test_tool_state.py`. inspect_ai's seam and deepagent's use of it are tested in its `tests/util/test_background.py` and `tests/agent/deepagent/test_deepagent_background.py`.

## Not this design

Adjacent problems noticed and left out.

- **A limit the member's agent enters itself, reached in a child** (inspect_swarm). The owner contains a fixed set: an error whose `source` is the member's node or a cap, with swarm nodes entered inside the member allowed only among the limits it combines. A custom agent that wraps a nested deepagent in its own `token_limit` creates a node outside that set, so the owner does not contain a child's error that holds it. No member in use does this; containing every node entered inside the owner would need the owner to read inspect_ai's limit trees.
- **deepagent's status for a child ended by a bare limit error that escapes its scope** (inspect_ai). Such a child reads `cancelled`, with no message; showing the limit's message, as `errored` shows its error, would tell the parent why.
- **Background work started by a controller, the verifier or the final step.** It goes to the target it inherits: at top level, the sample's task group while it is live, whose errors do not reach the runtime, and an outer member's owner when nested. No callback in the source, examples or satellites starts any; an owner around them, drained at the stop, would extend the guarantee.
- **Unowned concurrency in members.** Raw `asyncio` tasks and detached sandbox processes; a harness-validity check could report sandbox processes still running when a member ends.
