import json
import logging
import time
from collections.abc import Collection, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Literal, cast

import anyio
from inspect_ai.event import (
    CommunicationEvent,
    CommunicationWait,
    Event,
    ModelEvent,
    SandboxEvent,
    ScoreEvent,
    SpanBeginEvent,
    ToolEvent,
)
from inspect_ai.log._samples import sample_active
from inspect_ai.log._transcript import transcript
from inspect_ai.model import ModelAPI, ModelUsage
from inspect_ai.model._model import (
    CollectedGeneration,
    collect_model_events,
    sample_model_usage,
)
from inspect_ai.scorer import Value
from inspect_ai.util import Limit, current_span_id, sample_limits
from inspect_ai.util._sandbox._framework_operation import (
    in_framework_sandbox_operation,
)
from inspect_ai.util._span import AGENT_SPAN_TYPE
from pydantic import BaseModel, ConfigDict

from ._budget import Budget, Lever, MeterNodes, cost_node, token_node
from ._critical_path import PathLog
from ._fence import utf8_bytes

logger = logging.getLogger(__name__)

# The relative tolerance on the unattributed cost. The sample's cost over the interval
# is the difference of two cumulative sums, which carry the rounding error of the whole
# sample's cost so far, and the meters sum per call; so the tolerance is relative to the
# cumulative cost of the models in the interval, not to the interval's cost.
COST_TOLERANCE = 1e-9

_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "input_tokens_cache_write",
    "input_tokens_cache_read",
    "reasoning_tokens",
)


class Meter(BaseModel):
    """Usage and cost recorded by one of the swarm's meters.

    A meter counts the model calls made in its context: one member's, the runtime's, the final step's, or the whole swarm's.
    """

    model_config = ConfigDict(use_attribute_docstrings=True)

    usage: ModelUsage
    """Token usage of the calls recorded, except those made while token metering was suspended (approval and review calls)."""

    cost: float
    """Cost in dollars of the priced calls recorded, including those made while token metering was suspended. A call made while cost metering was suspended adds no cost here; its cost stays in the sample's usage and is unattributed."""

    suspended_cost: float
    """The part of `cost` recorded while token metering was suspended (approval and review calls)."""


class Calls(BaseModel):
    """Counts of the model events in the swarm, or in one member's spans.

    `errored`, `no_usage` and `unpriced` count calls whose cost is missing, so any of them above zero makes the cost a lower bound.
    """

    model_config = ConfigDict(use_attribute_docstrings=True)

    calls: int = 0
    """Model calls that completed, cache replays excluded."""

    cache_replays: int = 0
    """Model events replayed from the cache (`cache="read"`). They cost nothing."""

    errored: int = 0
    """Model calls that ended in an error or were cancelled, plus the requests a provider's client retried inside one call. Their usage is unknown."""

    no_usage: int = 0
    """Model calls that completed with output but no usage."""

    unpriced: int = 0
    """Model calls that completed with usage but no cost (`total_cost` is `None`)."""


class MemberLedger(BaseModel):
    """One member's entry in the swarm's ledger."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    name: str
    """The member's name."""

    status: str | None
    """How the member ended (`submitted`, `swarm_cap`, ...), or `None` for a member never started."""

    bridged: bool
    """The member runs a CLI agent through Inspect's agent bridge: declared with `member(..., bridged=True)`, or an `inspect_swe` agent left undeclared."""

    meter: Meter
    """Usage and cost of the calls made in the member's context."""

    calls: Calls
    """Model events in the member's spans."""

    cancelled: bool
    """The member's agent was cancelled, or the swarm's hard stop cancelled its background drain after the agent had returned. A hard stop during the drain keeps the agent's status, so `cancelled` can be `True` with `status="submitted"`. The agent is cancelled by the hard stop after a grace period, a member time limit or a cancellation from outside the swarm."""

    background_started: int = 0
    """Tasks the member's agent started with `background()`, such as `deepagent()` background subagents."""

    background_cancelled: int = 0
    """Of `background_started`, the tasks that were cancelled: still running when the member's drain ended, or cancelled by an error from the member's work or by the hard stop."""

    end_origin: str | None = None
    """Who asked the member to end, when an end request decided how it ended, as `MemberResult.end_origin`. `None` when no end request did."""


class SwarmLedger(BaseModel):
    """Realized usage and cost of one run of the swarm, and how complete they are.

    The swarm writes its ledger once, when it ends, to the sample store as `inspect_swarm:ledger` and as a `SwarmEvent` of kind `ledger` whose `data` is the store entry. Read it from a sample with `swarm_ledger()`.

    The store entry's shape follows `version`. This inspect_swarm reads version 1 only.
    """

    model_config = ConfigDict(use_attribute_docstrings=True)

    version: Literal[1] = 1
    """Format version of the ledger."""

    budget: Budget
    """The swarm's budget as configured."""

    caps: dict[str, float | None]
    """The swarm's caps, derived or explicit, keyed by `cost` (dollars), `tokens` and `time` (seconds). `None` for a kind with no cap."""

    sample_limits: dict[str, float | None]
    """The sample's limits when the swarm started, keyed by `token`, `cost`, `message`, `turn`, `working` and `time`. `None` for a limit not set."""

    members: list[MemberLedger]
    """Each member, in roster order."""

    runtime: Meter
    """Calls made by the swarm's runtime, such as the controller's."""

    final: Meter
    """Calls made by the final step, which chooses the answer."""

    swarm: Meter
    """Every call in the swarm's context: the members, the runtime, the final step and anything else."""

    calls: Calls
    """Model events in the swarm's span tree: the members, the runtime and the final step."""

    unpriced_calls_recorded: int
    """Calls the swarm meter recorded with usage but no cost."""

    sample_delta: ModelUsage
    """The sample's model usage over the swarm's lifetime, summed over its models."""

    unattributed: ModelUsage
    """What the sample used over the swarm's lifetime that the swarm meter did not record: tokens are `sample_delta` minus `swarm.usage`, and `total_cost` is `sample_delta`'s cost minus `swarm.cost`."""

    unpriced_models: list[str]
    """Models in `sample_delta` with tokens but no cost."""

    native_compaction_classes: list[str]
    """The `ModelAPI` classes that override `compact()`, among those of the models the swarm's generations used. Native compaction emits model events, but the ledger still marks the totals incomplete whenever this list is nonempty."""

    overshoot: dict[str, float]
    """How far usage at the end went past each cap, keyed by `cost`, `tokens` and `time`. Only kinds over their cap appear."""

    stop_reason: str | None
    """The reason the swarm stopped its members, from the first stop begun: `sample_limit` when a sample token, cost, turn or message limit began it. `None` when no stop began, and in place of `operator` when the swarm failed or was cancelled."""

    ended_by: str | None
    """The sample limit (`sample_limit:<type>`) or operator interrupt (`operator`) that ended the swarm, even during its own stop. A sample limit the swarm stopped on is named however the swarm then ended. `unknown` when an outside cause may have ended it but cannot be named. `None` when nothing from outside ended it."""

    interrupted: bool
    """An error or a cancellation ended the swarm before or during its final step. A sample limit the swarm stopped on does not, even when it ended the final step."""

    final_cancelled: bool
    """The final step was cancelled."""

    resumed: bool
    """The sample resumed from a checkpoint, so the swarm restarted its caps from zero. Swarms now refuse checkpointing, so only logs from earlier versions can have it true."""

    total_complete: bool
    """No call is known to be missing from the swarm's usage and cost: no member, member background task or final step was cancelled, the swarm was not interrupted, every call completed with priced usage, every model in `sample_delta` is priced, and no model the swarm generated with can compact natively."""

    attribution_complete: bool
    """`total_complete`, and the swarm meter recorded all the sample used over the swarm's lifetime: `unattributed` is zero, to within rounding."""


# What the ledger needs to know about one member when the swarm ends.
@dataclass(frozen=True)
class MemberAccount:
    name: str
    status: str | None
    bridged: bool
    lever: Lever
    # None for a member never started
    span_id: str | None
    cancelled: bool
    background_started: int
    background_cancelled: int
    # the model calls in flight when a stop or an end cancelled one of the member's
    # boundary callback chains, by event id
    cancelled_calls: Sequence[str] = ()
    # the origin of the end request that decided how the member ended
    end_origin: str | None = None


# A model event as it last stood, with its live usage object.
@dataclass(frozen=True)
class CallRecord:
    span_id: str | None
    cache_read: bool
    errored: bool
    pending: bool
    # retries inside the call, by the provider's client
    retries: int
    usage: ModelUsage | None


# A tool event as it last stood.
@dataclass(frozen=True)
class ToolRecord:
    span_id: str | None
    function: str
    # as canonical JSON, so that equal arguments compare equal whatever their key order
    arguments: str


# An intermediate score event, from one task scorer in a call to score().
@dataclass(frozen=True)
class ScoreRecord:
    span_id: str | None
    # the scorer's name, as score() names it
    scorer: str | None
    value: Value
    # the runtime's clock (anyio.current_time()) when it was reported
    time: float


# A communication evidence event (a `CommunicationEvent` written by `_evidence.py`):
# its kind, the acting member and the channel; for `sent` and `delivered`, the record's id; for
# `sent`, the control that rejected the record, if one did, and otherwise its payload's
# UTF-8 bytes; for `read`, whether it showed a listing or an injection, and the
# latter's rendered UTF-8 bytes.
@dataclass(frozen=True)
class CommRecord:
    kind: str
    member: str
    channel: str
    record: str | None
    rejected: str | None
    payload_bytes: int
    listing: bool
    injected: bool
    injected_bytes: int


# A wait's evidence event (a `CommunicationEvent` of kind `waited`): the waiting member, what ended the
# wait, its duration and the seconds of it during which the member counted as waiting.
@dataclass(frozen=True)
class WaitRecord:
    member: str
    outcome: str
    duration: float
    idle: float


# A sandbox command that named the user it ran as, and was not one of Inspect's own
# sandbox operations.
@dataclass(frozen=True)
class ExecRecord:
    span_id: str | None
    user: str


# The spans, model events, tool events, intermediate score events, communication
# evidence and sandbox commands that named their user, other than Inspect's own sandbox
# operations, the transcript reports during the swarm's interval, kept as they happen
# rather than read back from the history: a bounded transcript serializes an event at
# its last update, which can come before Inspect prices its usage, and can evict it.
# Tool, score and communication events are kept in the order they began; waits, which
# name no one channel, are kept apart from the other communication events. Each report
# also goes to `path`, with the transcript's event count as its position, when the
# critical path is recorded.
class EventLog:
    def __init__(self, path: PathLog | None = None) -> None:
        self.path = path
        self._history = transcript().history
        self.parents: dict[str, str | None] = {}
        self.agent_spans: set[str] = set()
        self.calls: dict[str, CallRecord] = {}
        self.tools: dict[str, ToolRecord] = {}
        self.scores: list[ScoreRecord] = []
        self.comms: list[CommRecord] = []
        self.waits: list[WaitRecord] = []
        self.execs: list[ExecRecord] = []

    def __call__(self, event: Event) -> None:
        if self.path is not None:
            # the transcript notifies its subscribers before it counts a new event
            self.path(event, self._history.event_count)
        if isinstance(event, SpanBeginEvent):
            self.parents[event.id] = event.parent_id
            if event.type == AGENT_SPAN_TYPE:
                self.agent_spans.add(event.id)
        elif isinstance(event, ModelEvent):
            # the transcript gives every event a uuid before it reports it
            assert event.uuid is not None
            self.calls[event.uuid] = CallRecord(
                span_id=event.span_id,
                cache_read=event.cache == "read",
                errored=event.error is not None,
                pending=bool(event.pending),
                retries=event.retries or 0,
                usage=event.output.usage,
            )
        elif isinstance(event, ToolEvent):
            assert event.uuid is not None
            self.tools[event.uuid] = ToolRecord(
                span_id=event.span_id,
                function=event.function,
                arguments=json.dumps(
                    event.arguments, sort_keys=True, separators=(",", ":")
                ),
            )
        elif isinstance(event, ScoreEvent) and event.intermediate:
            # score() reports its events from the scoring task, so the clock is there
            self.scores.append(
                ScoreRecord(
                    span_id=event.span_id,
                    scorer=event.scorer,
                    value=event.score.value,
                    time=anyio.current_time(),
                )
            )
        elif isinstance(event, CommunicationEvent) and event.source == "inspect_swarm":
            if event.wait is not None:
                self.waits.append(_wait_record(event, event.wait))
            else:
                self.comms.append(_comm_record(event))
        elif (
            isinstance(event, SandboxEvent)
            and event.action == "exec"
            # reported synchronously, in the context of the call that made it, which
            # carries Inspect's mark on its own operations (the injected tools' launcher,
            # tool injection, in-loop scoring and the swarm's own commands)
            and not in_framework_sandbox_operation()
        ):
            user = (event.options or {}).get("user")
            if isinstance(user, str):
                self.execs.append(ExecRecord(span_id=event.span_id, user=user))


def _wait_record(event: CommunicationEvent, wait: CommunicationWait) -> WaitRecord:
    return WaitRecord(
        member=event.agent,
        outcome=wait.outcome,
        duration=wait.duration,
        idle=cast(float, event.data["idle"]),
    )


def _comm_record(event: CommunicationEvent) -> CommRecord:
    record: str | None = None
    rejected: str | None = None
    payload_bytes = 0
    if event.kind in ("sent", "delivered"):
        [record] = event.record_ids
    if event.send is not None:
        # only an accepted payload is measured, since a rejected one can be text no
        # UTF-8 encoder takes
        if event.send.rejected is not None:
            rejected = event.send.rejected.control
        else:
            assert event.send.record.content is not None
            payload_bytes = utf8_bytes(event.send.record.content)
    assert event.channel is not None
    return CommRecord(
        kind=event.kind,
        member=event.agent,
        channel=event.channel,
        record=record,
        rejected=rejected,
        payload_bytes=payload_bytes,
        listing=event.data.get("listing") is True,
        injected=event.data.get("via") == "inject",
        injected_bytes=cast(int, event.data.get("injected_bytes", 0)),
    )


# The ledger's view of the swarm's interval: what it reads when the swarm starts, and
# the ledger it builds from that and the runtime's state when the swarm ends. `roster`
# is the swarm's members, for the critical path; a resumed sample records none, since
# its transcript receives the earlier attempt's events, counted before they are notified
# and about commits this run did not make.
class LedgerInterval:
    def __init__(self, *, roster: Collection[str]) -> None:
        self._resumed = sample_resumed()
        self._events = EventLog(None if self._resumed else PathLog(roster))
        # the generations started in the swarm's context, members' and the runtime's
        # included, with the models that made them; each transcript event moves those
        # collected so far into the classes, so the list does not keep their events
        # alive for the whole swarm
        self._classes: set[str] = set()
        self._collecting = ExitStack()
        self._generations = self._collecting.enter_context(collect_model_events())
        self._unsubscribe = transcript()._subscribe(  # pyright: ignore[reportPrivateUsage]
            self._observe
        )
        self._span_id = current_span_id()
        self._start_usage = _usage_snapshot()
        self._start_time = time.monotonic()
        limits = sample_limits()
        self._sample_limits: dict[str, float | None] = {
            "token": limits.token.limit,
            "cost": limits.cost.limit,
            "message": limits.message.limit,
            "turn": limits.turn.limit,
            "working": limits.working.limit,
            "time": limits.time.limit,
        }

    @property
    def events(self) -> EventLog:
        return self._events

    def _observe(self, event: Event) -> None:
        self._events(event)
        self._take_generations()

    # moves the generations collected so far into the native compaction classes
    def _take_generations(self) -> None:
        if self._generations:
            self._classes |= native_compaction_classes(self._generations)
            self._generations.clear()

    # the model calls in flight now, by event id
    def pending_calls(self) -> list[str]:
        return [uuid for uuid, call in self._events.calls.items() if call.pending]

    # stops observing the transcript; idempotent, so that the swarm's end calls it
    # however the swarm ends
    def close(self) -> None:
        self._unsubscribe()
        self._collecting.close()

    # where the spans of the interval lie, given the spans of the members that entered one
    def places(self, member_spans: Mapping[str, str]) -> "SpanPlaces":
        return SpanPlaces(self._events.parents, self._span_id, member_spans)

    def ledger(
        self,
        *,
        budget: Budget,
        caps: Sequence[Limit],
        time_cap: float | None,
        members: Sequence[MemberAccount],
        runtime: Lever,
        final: MeterNodes,
        swarm: MeterNodes,
        stop_reason: str | None,
        ended_by: str | None,
        interrupted: bool,
        final_cancelled: bool,
    ) -> SwarmLedger:
        # synchronous, so that it runs under cancellation too
        self.close()
        places = self.places(
            {m.name: m.span_id for m in members if m.span_id is not None}
        )
        calls, member_calls = count_calls(self._events, places)
        delta, unpriced_models, cost_scale = _usage_delta(
            self._start_usage, _usage_snapshot()
        )
        swarm_meter = _meter(swarm)
        unattributed = _minus(delta, swarm_meter.usage)
        unattributed.total_cost = (delta.total_cost or 0.0) - swarm_meter.cost
        tolerance = COST_TOLERANCE * cost_scale
        if any((getattr(unattributed, f) or 0) < 0 for f in _TOKEN_FIELDS) or (
            unattributed.total_cost < -tolerance
        ):
            # the meters hold more than the sample recorded: a call counted twice
            logger.error(
                f"The swarm's ledger does not reconcile with the sample's usage: the swarm meter recorded more than the sample did over the swarm's lifetime. Unattributed: {unattributed.model_dump(exclude_none=True)}."
            )
        self._take_generations()
        classes = sorted(self._classes)
        member_ledgers = [
            MemberLedger(
                name=m.name,
                status=m.status,
                bridged=m.bridged,
                meter=_meter(m.lever),
                calls=member_calls.get(m.name, Calls()),
                cancelled=m.cancelled or self._in_flight(m, places),
                background_started=m.background_started,
                background_cancelled=m.background_cancelled,
                end_origin=m.end_origin,
            )
            for m in members
        ]
        total_complete = (
            # a cancelled agent loop, background ones included, may have had work in
            # flight that left no trace
            not any(m.cancelled or m.background_cancelled for m in member_ledgers)
            and not interrupted
            and not final_cancelled
            and calls.errored == 0
            and calls.no_usage == 0
            and calls.unpriced == 0
            and swarm.token_node.unpriced_calls == 0
            and not unpriced_models
            and not classes
        )
        attribution_complete = (
            total_complete
            and all((getattr(unattributed, f) or 0) == 0 for f in _TOKEN_FIELDS)
            and abs(unattributed.total_cost) <= tolerance
        )
        cap_values = _cap_values(caps, time_cap)
        return SwarmLedger(
            budget=budget,
            caps=cap_values,
            sample_limits=self._sample_limits,
            members=member_ledgers,
            runtime=_meter(runtime),
            final=_meter(final),
            swarm=swarm_meter,
            calls=calls,
            unpriced_calls_recorded=swarm.token_node.unpriced_calls,
            sample_delta=delta,
            unattributed=unattributed,
            unpriced_models=unpriced_models,
            native_compaction_classes=classes,
            overshoot=_overshoot(caps, time_cap, time.monotonic() - self._start_time),
            stop_reason=stop_reason,
            ended_by=ended_by,
            interrupted=interrupted,
            final_cancelled=final_cancelled,
            resumed=self._resumed,
            total_complete=total_complete,
            attribution_complete=attribution_complete,
        )

    # Whether a stop or an end that cancelled one of the member's boundary callback
    # chains interrupted a model call of the member's: one in flight at the
    # cancellation, in the member's spans, that did not then complete, so its usage is
    # unknown. A call that had already ended, a handled failure included, is not one.
    def _in_flight(self, member: MemberAccount, places: "SpanPlaces") -> bool:
        calls = [
            self._events.calls[uuid]
            for uuid in member.cancelled_calls
            if uuid in self._events.calls
        ]
        return any(
            (call.pending or call.errored) and places(call.span_id)[1] == member.name
            for call in calls
        )


# Where each span lies: whether it is in the swarm's tree, and the member whose spans
# hold it. With no swarm span (the swarm called outside any span), every span is in it.
class SpanPlaces:
    def __init__(
        self,
        parents: Mapping[str, str | None],
        swarm_span: str | None,
        member_spans: Mapping[str, str],
    ) -> None:
        self._parents = parents
        self._swarm_span = swarm_span
        self._owners = {span: name for name, span in member_spans.items()}
        self._places: dict[str | None, tuple[bool, str | None]] = {}

    def __call__(self, span: str | None) -> tuple[bool, str | None]:
        if span not in self._places:
            if span is None or span == self._swarm_span:
                found = (self._swarm_span is None or span == self._swarm_span, None)
            elif span in self._owners:
                found = (self(self._parents.get(span))[0], self._owners[span])
            elif span in self._parents:
                found = self(self._parents[span])
            else:
                # begun before the swarm started, and not the swarm's span
                found = (self._swarm_span is None, None)
            self._places[span] = found
        return self._places[span]


# Counts the model events in the swarm's span tree, and those in each member's spans.
def count_calls(events: EventLog, places: SpanPlaces) -> tuple[Calls, dict[str, Calls]]:
    total = Calls()
    per_member: dict[str, Calls] = {}
    for call in events.calls.values():
        inside, member = places(call.span_id)
        if inside:
            count_call(total, call)
        if member is not None:
            count_call(per_member.setdefault(member, Calls()), call)
    return total, per_member


# Counts one model event, as it last stood.
def count_call(calls: Calls, call: CallRecord) -> None:
    if call.cache_read:
        calls.cache_replays += 1
        return
    # each retry follows a failed request whose usage the event does not keep
    calls.errored += call.retries
    if call.errored or call.pending:
        # an event still pending once the swarm has drained never completed
        calls.errored += 1
    else:
        calls.calls += 1
        if call.usage is None:
            calls.no_usage += 1
        elif call.usage.total_cost is None:
            # read when the swarm ends: Inspect prices a call's usage in place,
            # after its event's last update when the call reaches a limit
            calls.unpriced += 1


# The ModelAPI classes that override compact(), among those of the models that made
# the generations. Native compaction emits model events, but the ledger keeps this
# capability check and marks the totals incomplete for any class found; a model that
# compacted without generating is not seen.
def native_compaction_classes(generations: Sequence[CollectedGeneration]) -> set[str]:
    found: set[str] = set()
    for generation in generations:
        cls = type(generation.model.api)
        if cls.compact is not ModelAPI.compact:
            found.add(f"{cls.__module__}.{cls.__qualname__}")
    return found


def sample_resumed() -> bool:
    # inspect_ai keeps the resume signal on the sample's checkpointer setup only
    active = sample_active()
    if active is None:
        return False
    resume = getattr(active.checkpointer, "_resume_checkpoint", None)
    return resume is not None and resume.attempt != "initial"


def _meter(meter: MeterNodes) -> Meter:
    return Meter(
        usage=meter.token_node.model_usage.model_copy(),
        cost=meter.cost_node.usage,
        suspended_cost=meter.cost_node.suspended_cost,
    )


def _usage_snapshot() -> dict[str, ModelUsage]:
    return {model: usage.model_copy() for model, usage in sample_model_usage().items()}


def _usage_delta(
    start: Mapping[str, ModelUsage], end: Mapping[str, ModelUsage]
) -> tuple[ModelUsage, list[str], float]:
    # the sample's usage over the interval, the models in it with tokens but no cost, and
    # the cumulative cost of the priced ones at the end
    total = ModelUsage()
    cost: float | None = None
    scale = 0.0
    unpriced: list[str] = []
    for model, usage in end.items():
        before = start.get(model, ModelUsage())
        delta = _minus(usage, before)
        # a provider may report component counts with a total of zero
        tokens = any(getattr(delta, f) for f in _TOKEN_FIELDS)
        if not tokens and usage.total_cost == before.total_cost:
            continue
        total = _plus(total, delta)
        if usage.total_cost is None:
            unpriced.append(model)
        else:
            cost = (cost or 0.0) + (usage.total_cost - (before.total_cost or 0.0))
            scale += abs(usage.total_cost)
    total.total_cost = cost
    return total, unpriced, scale


def _minus(a: ModelUsage, b: ModelUsage) -> ModelUsage:
    return _combine(a, b, -1)


def _plus(a: ModelUsage, b: ModelUsage) -> ModelUsage:
    return _combine(a, b, 1)


def _combine(a: ModelUsage, b: ModelUsage, sign: int) -> ModelUsage:
    # token fields only; an optional field stays None where neither has it
    def optional(x: int | None, y: int | None) -> int | None:
        return None if x is None and y is None else (x or 0) + sign * (y or 0)

    return ModelUsage(
        input_tokens=a.input_tokens + sign * b.input_tokens,
        output_tokens=a.output_tokens + sign * b.output_tokens,
        total_tokens=a.total_tokens + sign * b.total_tokens,
        input_tokens_cache_write=optional(
            a.input_tokens_cache_write, b.input_tokens_cache_write
        ),
        input_tokens_cache_read=optional(
            a.input_tokens_cache_read, b.input_tokens_cache_read
        ),
        reasoning_tokens=optional(a.reasoning_tokens, b.reasoning_tokens),
    )


def _cap_values(
    caps: Sequence[Limit], time_cap: float | None
) -> dict[str, float | None]:
    cost = cost_node(caps, "cap")
    tokens = token_node(caps, "cap")
    return {
        "cost": cost.limit if cost is not None else None,
        "tokens": tokens.limit if tokens is not None else None,
        "time": time_cap,
    }


def _overshoot(
    caps: Sequence[Limit], time_cap: float | None, elapsed: float
) -> dict[str, float]:
    usage: dict[str, tuple[float, float | None]] = {"time": (elapsed, time_cap)}
    cost = cost_node(caps, "cap")
    if cost is not None:
        usage["cost"] = (cost.usage, cost.limit)
    tokens = token_node(caps, "cap")
    if tokens is not None:
        usage["tokens"] = (tokens.usage, tokens.limit)
    return {
        kind: value - cap
        for kind, (value, cap) in usage.items()
        if cap is not None and value > cap
    }
