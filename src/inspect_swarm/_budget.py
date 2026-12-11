import logging
import math
from collections.abc import Callable, Mapping, Sequence, Set
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Literal

import anyio
import anyio.lowlevel
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import is_registry_object, registry_info
from inspect_ai.agent import Agent, AgentChannel
from inspect_ai.model import Model, ModelUsage
from inspect_ai.model._model_info import (
    _get_model_info_direct,  # pyright: ignore[reportPrivateUsage]
)
from inspect_ai.util import Limit, LimitExceededError, SampleLimits, sample_limits
from inspect_ai.util._limit import (
    _CostLimit,  # pyright: ignore[reportPrivateUsage]
    _LimitData,  # pyright: ignore[reportPrivateUsage]
    _MessageLimit,  # pyright: ignore[reportPrivateUsage]
    _TimeLimit,  # pyright: ignore[reportPrivateUsage]
    _TokenLimit,  # pyright: ignore[reportPrivateUsage]
    _TurnLimit,  # pyright: ignore[reportPrivateUsage]
    cost_limit_tree,
    token_limit_fields,
    token_limit_tree,
)
from pydantic import BaseModel, ConfigDict, model_validator

logger = logging.getLogger(__name__)


class Budget(BaseModel):
    """The swarm-wide budget.

    By default the swarm derives its caps from the sample's limits when it starts. The cost and token caps are what the sample has left of its cost and token limits, and the time cap holds back `reserve` of the sample's time limit. When the swarm stops, on a cap or on the sample's own limit, it stops its members, gives them up to `grace` seconds to finish the calls they have in flight, and then cancels the members still running. If the sample has a time limit, the grace period is capped at half its remaining time. A sample limit that stops the swarm is raised once the swarm has run its final step.

    Every field is a plain value, so each can be a task parameter, and two budgets that differ in any field are logged as different arguments.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", use_attribute_docstrings=True
    )

    cost: float | None = None
    """Swarm cost cap in dollars. `None` derives it from the sample's cost limit when `derive` is `True`, and sets no cap when it is `False`."""

    tokens: int | str | None = None
    """Swarm token cap. A string such as `"output:1m"` is parsed by `parse_token_limit()` and keeps its metering type. `None` derives it from the sample's token limit, with that limit's metering type, when `derive` is `True`, and sets no cap when it is `False`."""

    time: float | None = None
    """Seconds after which the swarm stops its members. `None` derives it from the sample's time limit when `derive` is `True`, and sets no cap when it is `False`."""

    reserve: float = 0.05
    """Fraction of the sample's time limit held back when the time cap is derived, so that the swarm stops, gives its members grace and runs its final step before the sample's time limit cancels it."""

    split: Literal["pool", "equal"] | tuple[float, ...] = "pool"
    """How the cost and token caps are divided between members: one shared pool, equal shares, or one weight per member in roster order. A member that uses up its share stops, and its unused share is not given to the others."""

    grace: float = 120.0
    """Seconds members have, at most, to finish calls already in flight after a stop. If the sample has a time limit, this period is capped at half its remaining time."""

    derive: bool = True
    """Whether a cap left `None` is derived from the sample's limit. `False` sets no such cap: sample token, cost, turn and message limits are raised after the swarm stops its members in order and runs its final step. Sample time and working limits still cancel it."""

    @model_validator(mode="after")
    def _check_fields(self) -> "Budget":
        for name, value in (("cost", self.cost), ("time", self.time)):
            if value is not None and not (math.isfinite(value) and value > 0):
                raise ValueError(
                    f"Budget.{name} must be None or a finite number greater than zero, got {value}."
                )
        if self.tokens is not None:
            try:
                tokens, _ = _token_cap(self.tokens)
            except ValueError as ex:
                raise ValueError(
                    f"Budget.tokens is not a valid token limit: {ex}"
                ) from ex
            if tokens <= 0:
                raise ValueError(
                    f"Budget.tokens must be greater than zero, got {self.tokens!r}."
                )
        if not (math.isfinite(self.reserve) and 0 <= self.reserve < 1):
            raise ValueError(
                f"Budget.reserve must be at least 0 and less than 1, got {self.reserve}."
            )
        if not (math.isfinite(self.grace) and self.grace >= 0):
            raise ValueError(
                f"Budget.grace must be a finite number of seconds, at least 0, got {self.grace}."
            )
        if isinstance(self.split, tuple):
            if not self.split:
                raise ValueError("Budget.split must not be an empty tuple of weights.")
            if not all(math.isfinite(w) and w > 0 for w in self.split):
                raise ValueError(
                    f"Budget.split weights must be finite numbers greater than zero, got {self.split}."
                )
        return self


def _token_cap(tokens: int | str) -> tuple[int, str]:
    # a token cap and its metering type, through Inspect's own parser
    fields = token_limit_fields(tokens)
    assert fields.tokens is not None
    return fields.tokens, fields.type or "all"


# The swarm's caps, derived or explicit, fixed at swarm start.
@dataclass(frozen=True)
class Caps:
    cost: float | None
    tokens: int | None
    token_type: str
    time: float | None
    # the sample's limits are live, so the sample-limit watch stops the swarm at them;
    # False after the solvers (a scorer's swarm), where a derived cap must test itself
    watched: bool = True


def derive_caps(budget: Budget, member_count: int, check_time: bool = True) -> Caps:
    # run at swarm start, inside the sample; without check_time, an explicit time cap
    # is compared with the sample's time limit later, by rederive_time_cap()
    if isinstance(budget.split, tuple) and len(budget.split) != member_count:
        raise ValueError(
            f"Budget.split has {len(budget.split)} weights but the swarm has {member_count} members."
        )
    limits = sample_limits()
    if limits.working.limit is not None:
        logger.warning(
            "The sample has a working limit, which is unreliable under a swarm: members waiting on each other's model connections barely advance it. Use a time limit to bound the swarm."
        )

    sample_tokens = limits.token
    sample_token_type = (
        sample_tokens.type if isinstance(sample_tokens, _TokenLimit) else "all"
    )
    tokens: int | None
    if budget.tokens is not None:
        tokens, token_type = _token_cap(budget.tokens)
        # an explicit cap is compared with the sample's only when both meter the same tokens
        if token_type == sample_token_type:
            _check_explicit("token", tokens, sample_tokens)
    else:
        token_type = sample_token_type
        # whole tokens: the sample's limit and its metered usage are both whole
        derived = _remaining(sample_tokens) if budget.derive else None
        tokens = None if derived is None else math.floor(derived)

    cost = _cap("cost", budget.cost, limits.cost, budget)
    # an explicit cap is always above zero, so only a derived cap can be refused here
    _refuse_reached([("token", sample_tokens, tokens), ("cost", limits.cost, cost)])
    return Caps(
        cost=cost,
        tokens=tokens,
        token_type=token_type,
        time=_cap("time", budget.time, limits.time, budget, check_time),
        watched=_watchable(limits),
    )


def _watchable(limits: SampleLimits) -> bool:
    # after the solvers (a scorer's swarm), Inspect gives snapshots: no sample limit
    # applies, so there is nothing to watch
    return not (
        isinstance(limits.token, _LimitData) and isinstance(limits.cost, _LimitData)
    )


def rederive_time_cap(budget: Budget, caps: Caps) -> Caps:
    # the caps with a time cap derived from the sample's time limit again, after work
    # at swarm start (users isolation's setup) that used sample time the first
    # derivation counted on; an explicit time cap is fixed, and compared with the time
    # the sample has left now
    return replace(caps, time=_cap("time", budget.time, sample_limits().time, budget))


def _cap(
    kind: str,
    explicit: float | None,
    sample: Limit,
    budget: Budget,
    check: bool = True,
) -> float | None:
    if explicit is not None:
        if check:
            _check_explicit(kind, explicit, sample)
        return explicit
    if not budget.derive:
        return None
    if kind == "time":
        return _derived_time(sample, budget.reserve)
    return _remaining(sample)


def _remaining(sample: Limit) -> float | None:
    # a derived cost or token cap: what the sample has left of its limit, with no
    # reserve, since the sample-limit watch stops the swarm in order at the limit;
    # zero or less is refused by _refuse_reached()
    if sample.limit is None:
        return None
    return sample.limit - sample.usage


def _refuse_reached(caps: Sequence[tuple[str, Limit, float | None]]) -> None:
    # a cost or token cap of zero or less: the sample's limit is already reached.
    # Refused with the error the sample's node raises before a model call, so an
    # enclosing swarm holds it and the runner records the sample's limit; only where
    # that limit is live and its kind is not suspended, as a model call would find it.
    # Every reached kind is tried first, so one a model call would skip does not hide
    # one it would refuse.
    reached = [
        (kind, sample, cap)
        for kind, sample, cap in caps
        if cap is not None and cap <= 0
    ]
    for _, sample, _ in reached:
        if isinstance(sample, (_CostLimit, _TokenLimit)) and _applies(sample):
            sample.check(raise_for_equal=True)
    if reached:
        kind, sample, cap = reached[0]
        raise _not_positive(kind, sample, cap, "")


def _applies(sample: Limit) -> bool:
    # the sample's limit is live and its kind is not suspended, so a model call would
    # find it: not a scorer's snapshot (a `_LimitData`), not under suspend_*_limit()
    if isinstance(sample, _CostLimit):
        return not cost_limit_tree.is_suspended()
    if isinstance(sample, _TokenLimit):
        return not token_limit_tree.is_suspended()
    return not isinstance(sample, _LimitData)


def _derived_time(sample: Limit, reserve: float) -> float | None:
    if sample.limit is None:
        return None
    cap = sample.limit * (1 - reserve) - sample.usage
    if cap <= 0:
        raise _not_positive("time", sample, cap, " or lower Budget.reserve")
    return cap


def _not_positive(kind: str, sample: Limit, cap: float, remedy: str) -> ValueError:
    return ValueError(
        f"The swarm's {kind} cap, derived from the sample's {kind} limit of {sample.limit:,}, would be {cap:,}: the sample has already used {sample.usage:,}. Raise the sample's {kind} limit{remedy}."
    )


def _check_explicit(kind: str, cap: float, sample: Limit) -> None:
    # no warning where the sample's limit cannot end the swarm
    if sample.limit is None or not _applies(sample):
        return
    remaining = sample.limit - sample.usage
    if cap > remaining:
        # the sample's time limit cancels the swarm; its cost and token limits stop it
        # in order, but then refuse the final step's calls before they reach a provider.
        # A token formula need not add up: the sample's usage and the swarm's can
        # meter differently, so which limit stops the swarm first is not known.
        if kind == "time":
            end = "The sample's limit will end the swarm first, without a final step."
        else:
            formula = isinstance(sample, _TokenLimit) and sample.type not in (
                "all",
                "output",
            )
            first = (
                "can stop the swarm first: its formula can meter the sample's usage and the swarm's differently"
                if formula
                else "will stop the swarm first"
            )
            end = f"The sample's limit {first}. Once it is reached, the final step's calls to the model provider are refused."
        logger.warning(
            f"The swarm's {kind} cap ({cap:,}) is above the sample's remaining {kind} limit ({remaining:,}). {end}"
        )


def share_nodes(
    budget: Budget, caps: Caps, names: Sequence[str]
) -> dict[str, list[Limit]]:
    # each member's share of the cost and token caps, as the nodes its wrapper enters
    # below its lever; a pool has none. Run at swarm start, after derive_caps().
    if budget.split == "pool":
        return {}
    if caps.cost is None and caps.tokens is None:
        remedy = (
            "Set a cost or token limit on the sample or in the Budget"
            if budget.derive
            else "Set Budget.cost or Budget.tokens"
        )
        raise ValueError(
            f"Budget.split={budget.split!r} divides the swarm's cost and token caps, but the swarm has neither. {remedy}, or use split='pool'."
        )
    fractions = _fractions(budget.split, len(names))
    costs = None if caps.cost is None else _cost_shares(caps.cost, fractions)
    tokens = None if caps.tokens is None else _token_shares(caps.tokens, fractions)
    shares: dict[str, list[Limit]] = {}
    for i, name in enumerate(names):
        nodes: list[Limit] = []
        if costs is not None:
            nodes.append(SwarmCostNode(costs[i], owner=name, role="share"))
        if tokens is not None:
            nodes.append(
                SwarmTokenNode(tokens[i], caps.token_type, owner=name, role="share")
            )
        shares[name] = nodes
    return shares


def _fractions(
    split: Literal["equal"] | tuple[float, ...], count: int
) -> list[Fraction]:
    # each member's fraction of the caps, exact: large weights neither overflow nor
    # round a share away
    weights = [1.0] * count if split == "equal" else list(split)
    assert len(weights) == count
    total = sum(Fraction(w) for w in weights)
    return [Fraction(w) / total for w in weights]


def split_sentence(budget: Budget, caps: Caps, index: int, count: int) -> str | None:
    # the preamble's statement of the split, for the member at `index` in roster order;
    # None when the swarm has one member or no cap. Run at swarm start, after
    # share_nodes().
    if count == 1 or (caps.cost is None and caps.tokens is None and caps.time is None):
        return None
    if budget.split == "pool":
        return "The budget is shared by all members."
    kinds = " and ".join(
        kind
        for kind, cap in (("cost", caps.cost), ("token", caps.tokens))
        if cap is not None
    )
    if budget.split == "equal":
        return f"The swarm's {kinds} budget is split equally between the members; you stop when your share is used up."
    share = float(_fractions(budget.split, count)[index]) * 100
    return f"The swarm's {kinds} budget is split between the members in fixed shares; yours is {share:.3g}% of it, and you stop when it is used up."


def _cost_shares(cap: float, fractions: Sequence[Fraction]) -> list[float]:
    shares = [float(Fraction(cap) * f) for f in fractions]
    if 0 in shares:
        raise ValueError(
            f"Budget.split gives a member a cost share of zero: its weight is too small a fraction of the total to divide the swarm's cost cap of ${cap:,}. Use weights closer together."
        )
    return shares


def _token_shares(cap: int, fractions: Sequence[Fraction]) -> list[int]:
    # whole shares that sum to the cap: each member's floor, then one token at a time to
    # the largest fractional parts, ties by roster order
    exact = [cap * f for f in fractions]
    shares = [math.floor(x) for x in exact]
    by_fraction = sorted(range(len(exact)), key=lambda i: (shares[i] - exact[i], i))
    for i in by_fraction[: cap - sum(shares)]:
        shares[i] += 1
    if 0 in shares:
        raise ValueError(
            f"The swarm's token cap of {cap:,} is too small to split between its {len(fractions)} members: a member's share would be zero tokens. Raise the token cap, or use split='pool'."
        )
    return shares


def check_cost_data(
    models: Sequence[str | Model], *, built: Set[str] = frozenset()
) -> None:
    # run at swarm start when a swarm cost cap or a sample cost limit applies, as Inspect does for the task's models.
    # The lookup is the one metering uses at generation time, cached by the model's
    # string, so the check and the price charged agree. Two configurations that share
    # a model string share that cached price, as they do under Inspect's cost_limit.
    # `built` names the models of built members, known only by their logged name.
    missing = list(
        dict.fromkeys(
            str(model)
            for model in models
            if (info := _get_model_info_direct(model)) is None or info.cost is None
        )
    )
    if missing:
        remedy = "Use set_model_cost() or --model-cost-config to configure pricing."
        if any(name in built for name in missing):
            remedy += " A built member's model is looked up by its name alone; to look it up as configured, use the member's factory form, member(factory, args={'model': ...})."
        raise PrerequisiteError(
            f"A swarm cost cap or a sample cost limit requires cost data for every member's model. Missing cost data for: {', '.join(missing)}. {remedy}"
        )


def is_bridged(agent: Agent, bridged: bool | None) -> bool:
    # an explicit declaration wins; otherwise inspect_swe's agents are bridged
    if bridged is not None:
        return bridged
    return is_registry_object(agent) and registry_info(agent).name.startswith(
        "inspect_swe/"
    )


# What the bus, its tools and swarm_budget() need to know about the member they act
# for. The member wrapper sets `current_member`, runs the member inside `scope` and
# records its span in `span_id`.
@dataclass(eq=False)
class MemberContext:
    name: str
    # declared, or an inspect_swe agent; recorded in the ledger
    bridged: bool
    inject: bool = False
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    span_id: str | None = None
    # the agent channel of the member's own loop, bound by swarm_tools() where it is
    # first resolved, and whether ACP was bound to that channel then
    # with injection, bound at the turn gate instead
    loop: AgentChannel | None = None
    acp_bound: bool | None = None
    # the agent span of that loop, recorded at the same binding: the loop whose views
    # clear a persistent member's news while it is idle
    loop_span: str | None = None
    tools_wired: bool = False
    # the agent channel of the loop the turn gate holds: the first loop to reach the
    # gate in the member's own task, which can differ from `loop`
    turn_loop: AgentChannel | None = None
    # whether the member's boundary callbacks are running, for the bus's all-waiting
    # check and the background owner
    held: bool = False
    # whether the boundary callback the gate is awaiting while the member is held is the
    # operator's pause, the runtime's own registration rather than a caller's callback
    # labelled `operator`; False between callbacks and in a persistent member's idle
    # wait: the bus counts a member held by the operator's pause as active
    operator_hold: bool = False
    # set when the member first uses a tool from swarm_bridged_tools(), which a member
    # whose loop swarm_tools() binds cannot also use
    bridge_used: bool = False
    # the member's background tasks not yet finished, kept by its owner, for the bus's
    # all-waiting check
    background_running: int = 0
    # set when the member starts background work, which the operator's pause guard
    # refuses
    background: bool = False
    # called, set by the member's gate, as the member starts background work: it
    # withdraws the operator's pause, and says whether a held member may start it
    background_starting: Callable[[], bool] = lambda: False
    # called, set by the runtime, as soon as an error that ends the member and the swarm
    # is known in the member's work, before any cleanup awaits
    fatal: Callable[[], None] = lambda: None
    # called, set by the runtime, with each limit error holding a sample limit that the
    # member's work ends on: the runtime keeps the first and stops the swarm
    hold: Callable[[LimitExceededError], None] = lambda error: None


current_member: ContextVar[MemberContext | None] = ContextVar(
    "inspect_swarm_current_member", default=None
)

NodeRole = Literal["meter", "cap", "share", "limit", "lever"]

_LimitType = Literal["token", "cost", "turn", "message", "custom"]


class SwarmNode(Limit):
    # the member that owns this node, or None for the swarm's shared nodes
    owner: str | None
    role: NodeRole
    # set by the runtime on the swarm's caps
    stop_swarm: Callable[[str], None] | None = None
    # set by the runtime on the swarm meter's nodes: the runtime's hold, which the node
    # gives the sample's limit error of its kind on every check that reaches it
    hold: Callable[[LimitExceededError], None] | None = None

    def exceeded(
        self,
        type: _LimitType,
        kind: str,
        value: float,
        limit: float,
        values: str,
        reason: str | None = None,
    ) -> None:
        if self.stop_swarm is not None:
            # here rather than where the error is caught: a member's background work
            # ends alone on it, as the member's background owner contains it, and agent
            # code may catch it and go on or return normally
            self.stop_swarm("swarm_cap")
        raise LimitExceededError(
            type,
            value=value,
            limit=limit,
            message=self._message(kind, values, reason),
            source=self,
        )

    def stop_cause(self, type: str) -> str:
        # the member status this node gives when it stops a member
        match self.role:
            case "cap" | "meter":
                return "swarm_cap"
            case "share":
                return "share"
            case "lever":
                return "stopped"
            case "limit":
                return f"member_limit:{type}"

    def _message(self, kind: str, values: str, reason: str | None) -> str:
        match self.role:
            case "lever":
                return f"Stopped by the swarm: {reason}"
            case "cap" | "meter":
                return f"Swarm {kind} cap reached. {values}"
            case "share" | "limit":
                return (
                    f"Swarm member '{self.owner}' {kind} {self.role} reached. {values}"
                )


class SwarmTokenNode(SwarmNode, _TokenLimit):
    def __init__(
        self,
        limit: int | None,
        type: str = "all",
        *,
        owner: str | None,
        role: NodeRole,
        testing: bool = True,
    ) -> None:
        super().__init__(limit, type)
        self.owner = owner
        self.role = role
        # False for a derived cap: it reports and divides its limit but never raises,
        # since the sample-limit watch stops the swarm at the same budget
        self.testing = testing
        self.unpriced_calls = 0
        # a lever's stop gate for calls made while cost metering is suspended, when
        # Inspect skips the cost tree and its gate there
        self.reason: str | None = None
        # with `hold`, the sample's token limit, which the node watches
        self.watched: _TokenLimit | None = None

    @property
    def model_usage(self) -> ModelUsage:
        return self._usage

    def record(self, usage: ModelUsage) -> None:
        super().record(usage)
        if usage.total_cost is None:
            self.unpriced_calls += 1

    # The sample-limit watch: checked exactly when the sample's node is, after it and
    # with the same comparison, so it holds the sample's error on every check on which
    # that node raises. It raises nothing itself.
    def _watch(self, raise_for_equal: bool) -> None:
        sample = self.watched
        assert sample is not None and self.hold is not None
        limit = sample.limit
        total = sample.usage
        if limit is None or not (total > limit or (raise_for_equal and total == limit)):
            return
        # the error as the sample's node raises it
        status = "reached" if total == limit else "exceeded"
        values = f"value: {total:,}; limit: {limit:,}"
        match sample.type:
            case "all":
                message = f"Token limit {status}. {values}"
            case "output":
                message = f"Output token limit {status}. {values}"
            case _:
                message = f"Token limit {status} ({sample.type}). {values}"
        self.hold(
            LimitExceededError(
                "token", value=total, limit=limit, message=message, source=sample
            )
        )

    def _check_self(self, raise_for_equal: bool = False) -> None:
        if self.hold is not None:
            self._watch(raise_for_equal)
        total = self._metering.value(self._usage)
        if self.reason is not None and cost_limit_tree.is_suspended():
            self.exceeded("custom", "token", total, total, "", self.reason)
            return
        limit = self.limit
        if (
            self.testing
            and limit is not None
            and (total > limit or (raise_for_equal and total == limit))
        ):
            kind = "token" if self.type == "all" else f"token ({self.type})"
            self.exceeded(
                "token", kind, total, limit, f"value: {total:,}; limit: {limit:,}"
            )


class SwarmCostNode(SwarmNode, _CostLimit):
    def __init__(
        self,
        limit: float | None = None,
        *,
        owner: str | None,
        role: NodeRole,
        testing: bool = True,
    ) -> None:
        super().__init__(limit)
        self.owner = owner
        self.role = role
        # as the token node's
        self.testing = testing
        # the part of the cost recorded while token metering was suspended
        self.suspended_cost = 0.0
        # a lever's stop gate: once closed, the node refuses every call it is checked
        # for, and raises after a call in flight
        self.reason: str | None = None
        # with `hold`, the sample's cost limit, which the node watches
        self.watched: _CostLimit | None = None

    def record(self, cost: float) -> None:
        super().record(cost)
        if token_limit_tree.is_suspended():
            self.suspended_cost += cost

    # The sample-limit watch, as the token node's.
    def _watch(self, raise_for_equal: bool) -> None:
        sample = self.watched
        assert sample is not None and self.hold is not None
        limit = sample.limit
        cost = sample.usage
        if limit is None or not (cost > limit or (raise_for_equal and cost == limit)):
            return
        # the error as the sample's node raises it
        status = "reached" if cost == limit else "exceeded"
        self.hold(
            LimitExceededError(
                "cost",
                value=cost,
                limit=limit,
                message=f"Cost limit {status}. value: ${cost:,.4f}; limit: ${limit:,.4f}",
                source=sample,
            )
        )

    def _check_self(self, raise_for_equal: bool = False) -> None:
        if self.hold is not None:
            self._watch(raise_for_equal)
        cost = self.usage
        if self.reason is not None:
            self.exceeded("custom", "cost", cost, cost, "", self.reason)
            return
        limit = self.limit
        if (
            self.testing
            and limit is not None
            and (cost > limit or (raise_for_equal and cost == limit))
        ):
            self.exceeded(
                "cost",
                "cost",
                cost,
                limit,
                f"value: ${cost:,.4f}; limit: ${limit:,.4f}",
            )


# A meter for the ledger: a token-tree node and a cost-tree node, with no limits. The
# token-tree node meters tokens and counts unpriced calls; the cost-tree node meters
# cost.
class MeterNodes:
    def __init__(self, *, owner: str | None, role: NodeRole = "meter") -> None:
        self.token_node = SwarmTokenNode(None, owner=owner, role=role)
        self.cost_node = SwarmCostNode(owner=owner, role=role)

    @property
    def nodes(self) -> list[Limit]:
        return [self.token_node, self.cost_node]

    # Makes these nodes the sample-limit watch: each watches the sample's limit of its
    # kind and gives `hold` that limit's error on every check that reaches it.
    def watch(self, hold: Callable[[LimitExceededError], None]) -> None:
        limits = sample_limits()
        if not _watchable(limits):
            return
        assert isinstance(limits.token, _TokenLimit)
        assert isinstance(limits.cost, _CostLimit)
        self.token_node.watched = limits.token
        self.cost_node.watched = limits.cost
        self.token_node.hold = self.cost_node.hold = hold


# A member's (or the runtime's) meter, with no limit until the runtime stops it.
class Lever(MeterNodes):
    def __init__(self, *, owner: str | None) -> None:
        super().__init__(owner=owner, role="lever")

    @property
    def reason(self) -> str | None:
        return self.cost_node.reason

    def close(self, reason: str) -> None:
        # closes the stop gate on both nodes, so a call is refused whichever tree is
        # suspended; the first reason stays
        if self.cost_node.reason is None:
            self.cost_node.reason = reason
            self.token_node.reason = reason

    def stop_error(self, reason: str) -> LimitExceededError:
        # closes the lever and returns the error its next check would raise, for the
        # turn gate to end the member at a boundary
        self.close(reason)
        node = self.cost_node
        cost = node.usage
        return LimitExceededError(
            "custom",
            value=cost,
            limit=cost,
            message=node._message("cost", "", node.reason),  # pyright: ignore[reportPrivateUsage]
            source=node,
        )


class SwarmTurnNode(SwarmNode, _TurnLimit):
    def __init__(self, limit: int | None, *, owner: str) -> None:
        super().__init__(limit)
        self.owner = owner
        self.role = "limit"

    def _check_self(self, raise_for_equal: bool = False) -> None:
        limit = self.limit
        if limit is not None and (
            self._turns > limit or (raise_for_equal and self._turns == limit)
        ):
            self.exceeded(
                "turn",
                "turn",
                self._turns,
                limit,
                f"value: {self._turns:,}; limit: {limit:,}",
            )


class SwarmMessageNode(SwarmNode, _MessageLimit):
    def __init__(self, limit: int | None, *, owner: str) -> None:
        super().__init__(limit)
        self.owner = owner
        self.role = "limit"

    def check(self, count: int, raise_for_equal: bool) -> None:
        # a message node has no ancestors to check
        limit = self.limit
        if limit is not None and (
            count > limit or (raise_for_equal and count == limit)
        ):
            self.exceeded(
                "message",
                "message",
                count,
                limit,
                f"count: {count:,}; limit: {limit:,}",
            )


# A member time limit that pauses while the member is held at a turn boundary: its
# deadline and its usage count only the time the member was not held. Otherwise it is
# Inspect's time limit, and raises its error.
class SwarmTimeNode(_TimeLimit):
    def __init__(self, limit: float | None) -> None:
        super().__init__(limit)
        self._held_since: float | None = None

    def overdue(self) -> bool:
        # its deadline has passed, or its scope already has a cancellation requested;
        # never before it is entered, when it has no scope
        scope = getattr(self, "_cancel_scope", None)
        if scope is None:
            return False
        return scope.cancel_called or scope.deadline <= anyio.current_time()

    async def expire(self) -> None:
        # delivers the overdue cancellation now, whatever the backend: on asyncio the
        # deadline's own cancellation comes from a timer a bare checkpoint can precede
        self._cancel_scope.cancel()
        await anyio.lowlevel.checkpoint()

    def pause(self) -> None:
        self._held_since = anyio.current_time()
        self._cancel_scope.deadline = math.inf

    def resume(self) -> None:
        if self._held_since is None:
            return
        assert self._start_time is not None
        self._start_time += anyio.current_time() - self._held_since
        self._held_since = None
        self._refresh_deadline()

    @property
    def usage(self) -> float:
        if self._held_since is not None and self._start_time is not None:
            return self._held_since - self._start_time + self._prior_elapsed
        return super().usage


def cost_node(nodes: Sequence[Limit], role: NodeRole) -> SwarmCostNode | None:
    return next(
        (n for n in nodes if isinstance(n, SwarmCostNode) and n.role == role), None
    )


def token_node(nodes: Sequence[Limit], role: NodeRole) -> SwarmTokenNode | None:
    return next(
        (n for n in nodes if isinstance(n, SwarmTokenNode) and n.role == role), None
    )


@dataclass(frozen=True)
class BudgetUsage:
    """One capped kind of the swarm's budget, and what has been used of it."""

    cap: float
    """The swarm's cap: dollars, tokens or seconds."""

    used: float
    """What the whole swarm has used of the cap so far."""

    share: float | None = None
    """The member's own share of the cap when the budget is split, else `None`. Time is never split."""

    share_used: float | None = None
    """What the member has used of its share, when it has one."""


@dataclass(frozen=True)
class SwarmBudget:
    """The swarm's budget as a member sees it, from `swarm_budget()`."""

    split: Literal["pool", "equal"] | tuple[float, ...]
    """How the cost and token caps are divided between members, as `Budget.split`."""

    cost: BudgetUsage | None
    """The cost cap in dollars, or `None` when the swarm has none."""

    tokens: BudgetUsage | None
    """The token cap, or `None` when the swarm has none."""

    token_type: str
    """The tokens the token cap meters: `all`, or a metering type such as `output`."""

    time: BudgetUsage | None
    """The time cap, and the seconds since the swarm started, or `None` when the swarm has none."""


# The budget of one run of the swarm, as `swarm_budget()` reads it: the configured
# budget, the cap nodes, the time cap and the run's start, and each member's context and
# share nodes. A member of another run with the same name has a context of its own.
@dataclass(frozen=True)
class BudgetState:
    budget: Budget
    caps: Sequence[Limit]
    time: float | None
    start: float
    members: Mapping[str, tuple[MemberContext, Sequence[Limit]]]


current_budget: ContextVar[BudgetState | None] = ContextVar(
    "inspect_swarm_current_budget", default=None
)


def swarm_budget() -> SwarmBudget:
    """The budget of the swarm the caller runs in.

    Reports the swarm's cap per kind and how much of it the whole swarm has used, and, when the budget is split and the caller is a member, the member's share and its usage. By default the cost and token caps are what the sample had left of its limits when the swarm started, and the time cap holds back part of the sample's time limit, which `sample_limits()` does not show. Under `Budget(derive=False)` the swarm has only the caps given explicitly, and the sample's limits, which `sample_limits()` reports, can still end the run.

    Returns:
        The budget as the caller sees it.

    Raises:
        RuntimeError: If called outside a running swarm.
    """
    state = current_budget.get()
    if state is None:
        raise RuntimeError(
            "swarm_budget() was called outside a swarm; call it from a swarm member or its tools."
        )
    share: Sequence[Limit] = ()
    member = current_member.get()
    if member is not None:
        context, nodes = state.members.get(member.name, (None, ()))
        if context is member:
            share = nodes
    token_cap = token_node(state.caps, "cap")
    return SwarmBudget(
        split=state.budget.split,
        cost=_budget_usage(cost_node(state.caps, "cap"), cost_node(share, "share")),
        tokens=_budget_usage(token_cap, token_node(share, "share")),
        token_type=token_cap.type if token_cap is not None else "all",
        time=None
        if state.time is None
        else BudgetUsage(cap=state.time, used=anyio.current_time() - state.start),
    )


def _budget_usage(cap: Limit | None, share: Limit | None) -> BudgetUsage | None:
    if cap is None or cap.limit is None:
        return None
    return BudgetUsage(
        cap=cap.limit,
        used=cap.usage,
        share=share.limit if share is not None else None,
        share_used=share.usage if share is not None else None,
    )
