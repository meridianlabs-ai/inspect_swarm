import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import anyio
import pytest
from inspect_ai import Task, eval  # pyright: ignore[reportUnknownVariableType]
from inspect_ai._sentinel._scope import sentinel_solving
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai.agent import Agent, AgentState, agent, react, run
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent, SwarmEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._samples import sample_active
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    ChatMessageUser,
    CompactionNative,
    GenerateConfig,
    Model,
    ModelCost,
    ModelInfo,
    ModelOutput,
    ModelUsage,
    execute_tools,
    get_model,
    set_model_info,
)
from inspect_ai.scorer import CORRECT, Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, ToolInfo, tool
from inspect_ai.util import (
    Limit,
    LimitExceededError,
    background,
    cost_limit,
    message_limit,
    sample_limits,
    store,
    time_limit,
    token_limit,
    turn_limit,
)
from inspect_ai.util._limit import (
    UnmeteredCallError,
    _MessageLimit,
    _TimeLimit,
    _TokenLimit,
    suspend_cost_limit,
    suspend_token_limit,
)
from inspect_ai.util._limit_overrides import (
    sample_limit_override_scope,
    set_sample_limit_override,
)

from inspect_swarm import (
    Budget,
    Controller,
    StopReason,
    SwarmControl,
    Verdict,
    answer_result,
    artifact_result,
    leaderless,
    member,
    swarm,
    swarm_controller,
    swarm_result,
    synthesize,
)
from inspect_swarm._budget import SwarmCostNode, SwarmNode, SwarmTokenNode
from inspect_swarm._controller._control import SwarmRun
from inspect_swarm._evidence import LEDGER_KEY
from inspect_swarm._ledger import SwarmLedger
from inspect_swarm._record import SwarmResultRecord, _transcript_result

from .swarm_runtime import (
    TOKENS_PER_CALL,
    Script,
    cli,
    generator,
    run_swarm,
    sample,
    scripted_model,
    sleeper,
    statuses,
    swarm_events,
)
from .test_budget import _written_ledger
from .test_turn_seam import (
    _eval,  # pyright: ignore[reportPrivateUsage]
    _Ran,  # pyright: ignore[reportPrivateUsage]
    _react,  # pyright: ignore[reportPrivateUsage]
    _Recording,  # pyright: ignore[reportPrivateUsage]
    _submit,  # pyright: ignore[reportPrivateUsage]
)
from .test_turn_seam import (
    _ledger as _turn_seam_ledger,  # pyright: ignore[reportPrivateUsage]
)


def _controller(run: Any, name: str) -> Controller:
    @swarm_controller(name=name)
    def factory() -> Controller:
        return Controller(run)

    return factory()


def _logged(sample: EvalSample) -> SwarmResultRecord:
    record = swarm_result(sample)
    assert record is not None
    return record


# ---------------------------------------------------------------------------
# Member limits


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limit,calls,expected",
    [
        (lambda: token_limit(2 * TOKENS_PER_CALL), None, "member_limit:token"),
        # the metering type is kept: these calls use no input tokens
        (lambda: token_limit(1, type="input"), 3, "submitted"),
        (lambda: cost_limit(1.5), None, "member_limit:cost"),
        (lambda: turn_limit(2), None, "member_limit:turn"),
        (lambda: message_limit(4), None, "member_limit:message"),
        (lambda: time_limit(0.05), None, "member_limit:time"),
    ],
)
async def test_member_limits_are_recreated_for_each_member_and_run(
    limit: Any, calls: int | None, expected: str
) -> None:
    model = scripted_model(Script(delay=0.001), cost=1.0)
    agent_swarm = swarm(
        member(
            generator,
            args={"model": model, "calls": calls},
            count=3,
            limits=[limit()],
        ),
        controller=leaderless(stop="end"),
        channels=[],
    )
    # the same swarm runs twice, as for a second sample: no limit object is reused
    for _ in range(2):
        stop = await run_swarm(agent_swarm)
        assert stop.reason == "all_done"
        assert set(statuses(stop).values()) == {expected}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sample_limit,member_limit,expected",
    [
        pytest.param(1, 10, "submitted", id="member-limit-above-sample"),
        pytest.param(10, 1, "member_limit:message", id="member-limit-below-sample"),
        pytest.param(10, 10, "submitted", id="both-above"),
    ],
)
async def test_a_member_message_limit_applies_from_its_first_message(
    sample_limit: int, member_limit: int, expected: str
) -> None:
    # each member starts with two messages (the input and its preamble) and adds none:
    # its own message limit, not the sample's, decides whether that is allowed
    stop = await run_swarm(
        swarm(
            [
                member(
                    generator(scripted_model(), calls=0),
                    name="limited",
                    limits=[message_limit(member_limit)],
                ),
                member(
                    generator(scripted_model(), calls=0),
                    name="sibling",
                    limits=[message_limit(10)],
                ),
            ],
            channels=[],
        ),
        messages=sample_limit,
    )
    assert statuses(stop) == {"limited": expected, "sibling": "submitted"}


# ---------------------------------------------------------------------------
# Stopping


@pytest.mark.anyio
async def test_the_time_cap_stops_members_softly() -> None:
    stop = await run_swarm(
        swarm(
            generator(scripted_model(Script(delay=0.01)), calls=None),
            channels=[],
            budget=Budget(time=0.05),
        )
    )
    assert stop.reason == "swarm_time"
    assert statuses(stop) == {"generator": "stopped"}


@pytest.mark.anyio
async def test_grace_is_clipped_to_half_the_samples_remaining_time() -> None:
    # stopped at 0.1 s with 0.5 s of the sample left: 0.25 s of grace, not 100 s, so
    # the hard stop comes before the sample's time limit
    stop = await run_swarm(
        swarm(sleeper(), channels=[], budget=Budget(time=0.1, grace=100)),
        time=0.6,
    )
    assert stop.reason == "swarm_time"
    assert statuses(stop) == {"sleeper": "cancelled"}


@pytest.mark.anyio
async def test_isolation_setup_time_comes_out_of_the_derived_time_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the cap is derived from the time the sample has left once setup has ended. A cap
    # derived before setup would be larger by setup's time and could outlast the
    # sample, whose limit would then end the swarm without its final step. The bound
    # uses the sample's time at the end of setup, so runner speed cannot break it.
    after_setup: list[float] = []

    # a setup that takes time and leaves nothing to reap or count
    async def slow_setup(isolation: object, names: Sequence[str]) -> None:
        await anyio.sleep(0.1)
        after_setup.append(sample_limits().time.usage)

    monkeypatch.setattr("inspect_swarm._swarm.setup_isolation", slow_setup)
    await run_swarm(
        swarm(sleeper(0), channels=[], isolation="users"),
        time=60,
    )
    [used] = after_setup
    cap = SwarmLedger.model_validate(store().get(LEDGER_KEY)).caps["time"]
    assert cap is not None and cap <= 60 * (1 - Budget().reserve) - used


@pytest.mark.anyio
@pytest.mark.parametrize("left_after_setup,warned", [(10, True), (None, False)])
async def test_an_explicit_time_cap_is_checked_after_isolation_setup(
    left_after_setup: int | None,
    warned: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # a 30 s cap fits a 60 s sample until setup leaves it 10 s, after which the
    # sample's limit would end the swarm first, as the warning says. Setup shortens the
    # sample's time limit by a live override, so the time it leaves does not depend on
    # runner speed.
    async with sample(time=60):
        with _sample_time_limit() as set_time_limit:
            # a setup that leaves nothing to reap or count
            async def setup(isolation: object, names: Sequence[str]) -> None:
                if left_after_setup is not None:
                    set_time_limit(left_after_setup)

            monkeypatch.setattr("inspect_swarm._swarm.setup_isolation", setup)
            with caplog.at_level(logging.WARNING, logger="inspect_swarm"):
                await swarm(
                    sleeper(0),
                    channels=[],
                    isolation="users",
                    budget=Budget(time=30),
                )(AgentState(messages=[ChatMessageUser(content="task")]))
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "is above the sample's remaining time limit" in r.getMessage()
    ]
    assert len(warnings) == (1 if warned else 0)


@pytest.mark.anyio
async def test_the_first_stop_wins() -> None:
    # two members reach the cap, and the time cap fires during grace. The time cap's
    # timer starts with the swarm, so the cap must come first on wall-clock time: the
    # time cap is long enough to cover a slow runner's first model calls, and the grace
    # is twice it, so the sleeper is still running when the time cap fires
    time_cap = 1.0
    # the first model call in a process loads Inspect's provider modules and model
    # data, which can take longer than the time cap
    async with sample():
        await scripted_model().generate("warm up")
    spender = member(
        generator, args={"model": scripted_model(), "calls": None}, count=2
    )
    stop = await run_swarm(
        swarm(
            [spender, sleeper()],
            channels=[],
            budget=Budget(
                tokens=2 * TOKENS_PER_CALL, time=time_cap, grace=2 * time_cap
            ),
        )
    )
    reached = {m.name: m.time for m in stop.record.members if m.name != "sleeper"}
    assert all(t is not None and t < time_cap for t in reached.values()), (
        f"the cap was reached after the time cap: {reached}"
    )
    assert stop.reason == "swarm_cap"
    assert statuses(stop) == {
        "generator-1": "swarm_cap",
        "generator-2": "swarm_cap",
        "sleeper": "cancelled",
    }


@agent
def approver(
    model: Model,
    suspend: Callable[[], AbstractContextManager[None]] = suspend_token_limit,
) -> Agent:
    # two model calls made with token or cost metering suspended
    async def execute(state: AgentState) -> AgentState:
        with suspend():
            await model.generate("approve?")
            await model.generate("approve again?")
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize(
    "suspend", [suspend_token_limit, suspend_cost_limit], ids=["token", "cost"]
)
async def test_the_soft_stop_refuses_the_next_suspended_call(
    suspend: Callable[[], AbstractContextManager[None]],
) -> None:
    gate = anyio.Event()
    script = Script(gate=gate)

    async def run(control: SwarmControl) -> StopReason:
        control.start("approver")
        while script.started < 1:
            await anyio.sleep(0)
        gate.set()
        return "done"

    stop = await run_swarm(
        swarm(
            approver(scripted_model(script, cost=1.0), suspend),
            controller=_controller(run, f"limits_test_approval_{suspend.__name__}"),
            channels=[],
        )
    )
    assert statuses(stop) == {"approver": "stopped"}
    # the dispatched call completed; the next was refused by the lever's stop gate
    assert (script.started, script.calls) == (1, 1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "controller_calls,expected", [(0, "submitted"), (1, "swarm_cap")]
)
async def test_a_controllers_model_calls_count_against_the_swarm_cap(
    controller_calls: int, expected: str
) -> None:
    model = scripted_model(cost=1.0)

    async def run(control: SwarmControl) -> StopReason:
        for _ in range(controller_calls):
            await model.generate("plan")
        control.start("generator")
        async for _ in control.events():
            pass
        return "all_done"

    stop = await run_swarm(
        swarm(
            generator(model, calls=1),
            controller=_controller(run, f"limits_test_controller_{controller_calls}"),
            channels=[],
            budget=Budget(cost=1.5),
        )
    )
    assert statuses(stop) == {"generator": expected}


@pytest.mark.anyio
@pytest.mark.parametrize("staged", [False, True])
async def test_the_runtime_lever_and_member_levers_are_siblings(staged: bool) -> None:
    model = scripted_model(cost=10.0)

    async def run(control: SwarmControl) -> StopReason:
        await model.generate("plan")
        for m in control.members:
            control.start(m)
            if staged:
                async for _ in control.events():
                    pass
        async for _ in control.events():
            pass
        return "all_done"

    record = member(generator, args={"model": model}, count=2)
    cap = SwarmCostNode(100.0, owner=None, role="cap")
    async with sample():
        swarm_run = SwarmRun(
            [(record, "a"), (record, "b")],
            state=AgentState(messages=[]),
            input=[ChatMessageUser(content="task")],
            preambles={"a": "", "b": ""},
            caps=[cap],
            time=None,
            grace=1.0,
            budget=Budget(),
        )
        await swarm_run.run(run)
    # each member's call is charged to its own lever and the cap, never the runtime's
    assert [m.lever.cost_node.usage for m in swarm_run._members] == [10.0, 10.0]
    assert swarm_run._runtime_lever.cost_node.usage == 10.0
    assert cap.usage == 30.0


# ---------------------------------------------------------------------------
# Errors from members: the wrapper classifies every leaf


@agent
def grouped(model: Model) -> Agent:
    # generates inside a task group of its own, so its errors arrive grouped
    async def execute(state: AgentState) -> AgentState:
        async def generate() -> None:
            while True:
                await model.generate(state.messages)

        async with anyio.create_task_group() as tg:
            tg.start_soon(generate)
        return state

    return execute


@tool
def spend(model: Model) -> Tool:
    async def execute() -> str:
        """Ask the model."""
        while True:
            await model.generate("again")

    return execute


@agent
def tool_loop(model: Model) -> Agent:
    # the cap is reached in a tool, which returns it as a tool error
    async def execute(state: AgentState) -> AgentState:
        tools = [spend(model)]
        call = ModelOutput.for_tool_call("mockllm", "spend", {})
        state.messages.append(call.message)
        result = await execute_tools(state.messages, tools)
        state.messages.extend(result.messages)
        [reply] = result.messages
        assert isinstance(reply, ChatMessageTool) and reply.error is not None
        assert reply.error.type == "limit"
        await model.generate(state.messages)
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize(
    "agent_factory,limits,budget,expected",
    [
        # the member's own limit, bare and grouped
        (generator, [token_limit(TOKENS_PER_CALL)], Budget(), "member_limit:token"),
        (grouped, [token_limit(TOKENS_PER_CALL)], Budget(), "member_limit:token"),
        # the swarm cap, bare, grouped and after a tool error
        (generator, [], Budget(tokens=TOKENS_PER_CALL), "swarm_cap"),
        (grouped, [], Budget(tokens=TOKENS_PER_CALL), "swarm_cap"),
        (tool_loop, [], Budget(tokens=TOKENS_PER_CALL), "swarm_cap"),
        # the member's share, grouped and after a tool error, below the cap
        (grouped, [], Budget(tokens=4 * TOKENS_PER_CALL, split="equal"), "share"),
        (tool_loop, [], Budget(tokens=4 * TOKENS_PER_CALL, split="equal"), "share"),
    ],
)
async def test_the_swarms_own_errors_become_statuses(
    agent_factory: Any, limits: list[Limit], budget: Budget, expected: str
) -> None:
    kwargs: dict[str, Any] = {"calls": None} if agent_factory is generator else {}
    stop = await run_swarm(
        swarm(
            [
                member(
                    agent_factory(scripted_model(), **kwargs),
                    name="member",
                    limits=limits,
                ),
                # a sibling with nothing to do but return
                member(generator(scripted_model(), calls=0), name="sibling"),
            ],
            controller=leaderless(stop="end"),
            channels=[],
            budget=budget,
        )
    )
    assert stop.reason == ("swarm_cap" if expected == "swarm_cap" else "all_done")
    assert statuses(stop) == {"member": expected, "sibling": "submitted"}


# The outputs a react() member's model gives, by how the member ends.
def _react_outputs(end: str) -> list[ModelOutput]:
    match end:
        case "refusals":
            return [
                ModelOutput.from_content(
                    "mockllm", "I can't help with that.", stop_reason="content_filter"
                )
                for _ in range(3)
            ]
        case "overflow":
            return [ModelOutput.from_content("mockllm", "", stop_reason="model_length")]
        case _:
            return [ModelOutput.for_tool_call("mockllm", "submit", {"answer": "42"})]


@pytest.mark.parametrize(
    "end,expected,calls",
    [
        # react() gives up after three refusals in a row
        ("refusals", "unsubmitted", 3),
        # an overflow react() has no truncation or compaction to recover from
        ("overflow", "unsubmitted", 1),
        ("submit", "submitted", 1),
    ],
)
def test_a_react_member_that_returns_without_a_submit_is_unsubmitted(
    tmp_path: Path, end: str, expected: str, calls: int
) -> None:
    # react() runs only in a sample
    script = Script(outputs=_react_outputs(end))
    task = Task(
        dataset=[Sample(input="task")],
        solver=swarm(
            member(react(model=scripted_model(script)), name="member"), channels=[]
        ),
    )
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path), display="none")
    assert log.samples is not None
    [sample] = log.samples
    assert script.calls == calls
    [result] = _logged(sample).members
    assert result.status == expected


@pytest.mark.anyio
async def test_a_grouped_lever_stop_gives_the_same_status_as_a_bare_one() -> None:
    async def run(control: SwarmControl) -> StopReason:
        for m in control.members:
            control.start(m)
        async for _ in control.events():
            return "done"
        raise AssertionError("no member ended")

    stop = await run_swarm(
        swarm(
            [
                member(grouped(scripted_model(Script(delay=0.001))), name="grouped"),
                member(
                    generator(scripted_model(Script(delay=0.001)), calls=None),
                    name="bare",
                ),
                member(generator(scripted_model(), calls=0), name="quick"),
            ],
            controller=_controller(run, "limits_test_lever_grouped"),
            channels=[],
        )
    )
    assert statuses(stop) == {
        "grouped": "stopped",
        "bare": "stopped",
        "quick": "submitted",
    }


# Foreign errors a member can raise, by kind, and a sample limit, which the swarm
# holds.
_FOREIGN: dict[str, Callable[[], Exception]] = {
    "terminate": lambda: TerminateSampleError("terminated"),
    "crash": lambda: RuntimeError("foreign"),
}
_HELD: dict[str, Callable[[], Exception]] = {
    "sample_limit": lambda: LimitExceededError(
        "token", value=1, limit=1, source=sample_limits().token
    ),
}


@agent
def mixed(model: Model, foreign: Sequence[str] = ("crash",)) -> Agent:
    # captures a real limit error from the swarm's nodes, then raises it in a group
    # with foreign errors
    async def execute(state: AgentState) -> AgentState:
        try:
            while True:
                await model.generate(state.messages)
        except LimitExceededError as limit:
            errors = [(_FOREIGN | _HELD | _CUSTOM)[kind]() for kind in foreign]
            raise ExceptionGroup("mixed", [limit, *errors]) from None

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,budget",
    [
        pytest.param([token_limit(TOKENS_PER_CALL)], Budget(), id="member-limit"),
        pytest.param([], Budget(tokens=TOKENS_PER_CALL), id="swarm-cap"),
    ],
)
async def test_a_group_mixing_the_swarms_error_with_a_foreign_one_raises_only_the_foreign_leaf(
    limits: list[Limit], budget: Budget
) -> None:
    with pytest.raises(RuntimeError, match="foreign") as raised:
        await run_swarm(
            swarm(
                member(mixed(scripted_model()), limits=limits),
                channels=[],
                budget=budget,
            )
        )
    # the swarm's leaf was removed, so the foreign one escapes bare, not as a group
    assert type(raised.value) is RuntimeError


# ---------------------------------------------------------------------------
# An agent that stops itself: a custom limit error with no source


def _self_stop() -> LimitExceededError:
    return LimitExceededError("custom", value=1, limit=1, message="stuck")


async def _stuck(state: AgentState) -> bool:
    # a react() on_continue that stops a stuck agent, as inspect_boltons' loop limits do
    raise _self_stop()


def test_a_member_that_stops_itself_ends_alone_and_is_never_chosen(
    tmp_path: Path,
) -> None:
    # answers without a submit, so react() calls on_continue, which stops it
    stuck = Script(outputs=[ModelOutput.from_content("mockllm", "I am stuck.")])
    # slower, so it submits after the stuck member has ended
    solver = Script(
        outputs=[ModelOutput.for_tool_call("mockllm", "submit", {"answer": "42"})],
        delay=0.1,
    )
    task = Task(
        dataset=[Sample(input="task")],
        solver=swarm(
            [
                member(
                    react(model=scripted_model(stuck), on_continue=_stuck),
                    name="stuck",
                ),
                member(react(model=scripted_model(solver)), name="solver"),
            ],
            channels=[],
        ),
    )
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path), display="none")
    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is None
    record = _logged(sample)
    stopped, solved = record.members
    assert (stopped.status, stopped.submitted) == ("member_limit:custom", False)
    assert solved.status == "submitted"
    assert stopped.time is not None and solved.time is not None
    assert stopped.time < solved.time
    # the stopped member's output is the reply it gave, which first passes over
    assert stuck.calls == 1
    assert record.final.member == "solver"
    assert sample.output.completion.endswith("42")


# Limit errors an agent can raise itself, by kind.
_CUSTOM: dict[str, Callable[[], Exception]] = {
    "self_stop": _self_stop,
    # sourceless, but not custom
    "sourceless_token": lambda: LimitExceededError("token", value=1, limit=1),
    # a source the swarm does not own
    "sourced": lambda: LimitExceededError(
        "custom", value=1, limit=1, source=token_limit(1)
    ),
    "mixed": lambda: ExceptionGroup("mixed", [_self_stop(), RuntimeError("foreign")]),
}


@agent
def stopper(model: Model, error: str, grouped: bool = False) -> Agent:
    # generates once, then raises `error` bare or from a task group of its own
    async def execute(state: AgentState) -> AgentState:
        state.output = await model.generate(state.messages)

        async def stop() -> None:
            raise (_CUSTOM | _FOREIGN | _HELD)[error]()

        if grouped:
            async with anyio.create_task_group() as tg:
                tg.start_soon(stop)
        else:
            await stop()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("grouped", [False, True])
async def test_a_member_that_stops_itself_ends_member_limit_custom(
    grouped: bool,
) -> None:
    stop = await run_swarm(
        swarm(
            [
                member(
                    stopper(scripted_model(), "self_stop", grouped=grouped),
                    name="member",
                ),
                # still running when the member stops itself
                member(generator(scripted_model(Script(delay=0.05))), name="sibling"),
            ],
            controller=leaderless(stop="end"),
            channels=[],
        )
    )
    assert stop.reason == "all_done"
    assert statuses(stop) == {"member": "member_limit:custom", "sibling": "submitted"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,budget,expected",
    [
        ([token_limit(TOKENS_PER_CALL)], Budget(), "member_limit:token"),
        ([], Budget(tokens=TOKENS_PER_CALL), "swarm_cap"),
    ],
)
async def test_a_self_stop_grouped_with_the_swarms_error_keeps_the_swarms_status(
    limits: list[Limit], budget: Budget, expected: str
) -> None:
    stop = await run_swarm(
        swarm(
            member(
                mixed(scripted_model(), foreign=("self_stop",)),
                name="member",
                limits=limits,
            ),
            channels=[],
            budget=budget,
        )
    )
    assert statuses(stop) == {"member": expected}


@agent
def stops_while_built(grouped: bool = False) -> Agent:
    # the factory raises the stop, before there is an agent to stop
    raise ExceptionGroup("build", [_self_stop()]) if grouped else _self_stop()


@pytest.mark.anyio
@pytest.mark.parametrize("grouped", [False, True])
async def test_a_custom_stop_from_a_members_factory_is_foreign(grouped: bool) -> None:
    async with sample():
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(stops_while_built, args={"grouped": grouped}), channels=[]
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    assert (raised.value.type, raised.value.source) == ("custom", None)
    assert [m.status for m in ledger.members] == ["errored"]


@agent
def returns_nothing() -> Agent:
    # breaks the agent contract by returning None, which is not a stop of itself
    async def execute(state: AgentState) -> AgentState:
        return cast(AgentState, None)

    return execute


@pytest.mark.anyio
async def test_an_agent_that_returns_none_fails_the_sample() -> None:
    async with sample():
        with pytest.raises(AttributeError):
            await swarm(member(returns_nothing()), channels=[])(
                AgentState(messages=[ChatMessageUser(content="task")])
            )
        ledger = _ledger()
    assert [m.status for m in ledger.members] == ["errored"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error,raised,limit_type",
    [
        # only the foreign leaf, bare
        ("mixed", RuntimeError, None),
        ("sourced", LimitExceededError, "custom"),
        ("sourceless_token", LimitExceededError, "token"),
    ],
)
async def test_a_limit_error_the_member_does_not_own_still_propagates(
    error: str, raised: type[Exception], limit_type: str | None
) -> None:
    with pytest.raises(Exception) as escaped:
        await run_swarm(
            swarm(member(stopper(scripted_model(), error)), channels=[]),
        )
    assert type(escaped.value) is raised
    assert getattr(escaped.value, "type", None) == limit_type


@agent
def combines_its_limit_error(model: Model, where: str, lead: str) -> Agent:
    # agent code that combines a limit error with a sourceless one, through
    # LimitExceededError's `limits`, as Inspect's reductions combine the limits of a
    # group, in its own loop or in background work it starts and waits for. The error
    # it leads with is the one its call raised, or a stop of itself
    async def execute(state: AgentState) -> AgentState:
        done = anyio.Event()

        async def call() -> None:
            try:
                if lead == "self stop":
                    raise LimitExceededError("custom", value=1, limit=1)
                await model.generate("x")
            except LimitExceededError as ex:
                other = LimitExceededError("token", value=1, limit=1)
                # its fields are those of its first limit
                combined = LimitExceededError(
                    "token" if lead == "member limit" else "custom",
                    value=ex.value,
                    limit=ex.limit,
                    message=ex.message,
                    source=ex.source,
                    limits=[ex, other],
                )
                # the constructor makes the errors it combines its cause
                raise combined from combined.__cause__
            finally:
                done.set()

        if where == "foreground":
            await call()
        else:
            background(call)
            await done.wait()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["foreground", "background"])
@pytest.mark.parametrize("lead", ["member limit", "self stop"])
async def test_a_combined_limit_error_holding_a_limit_the_member_does_not_own_propagates(
    where: str, lead: str
) -> None:
    # the error is led by the member's own token limit, or by a stop of itself, either
    # of which alone would be the member's; the sourceless token limit beside it is no
    # one's, so the error is foreign as a whole and reaches the sample, rather than
    # ending the member or the background task alone
    async with sample():
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(
                    combines_its_limit_error(scripted_model(), where, lead),
                    limits=[token_limit(TOKENS_PER_CALL // 2)],
                ),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    first, second = raised.value.limits
    assert (first.type, second.type) == (
        ("token", "token") if lead == "member limit" else ("custom", "token")
    )
    assert second.source is None
    assert [m.status for m in ledger.members] == ["errored"]


@agent
def limits_its_call(model: Model, inner: Limit, where: str) -> Agent:
    # agent code that limits one model call itself and does not catch the limit's
    # error, in its own loop or in background work it starts and waits for
    async def execute(state: AgentState) -> AgentState:
        done = anyio.Event()

        async def call() -> None:
            try:
                with inner:
                    await model.generate("x")
            finally:
                done.set()

        if where == "foreground":
            await call()
        else:
            background(call)
            await done.wait()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["foreground", "background"])
@pytest.mark.parametrize("member_limit", [False, True])
async def test_a_limit_agent_code_enters_itself_is_foreign_even_behind_a_member_limit(
    where: str, member_limit: bool
) -> None:
    # the $1, 50-token call crosses the agent's own token limit and, when the member
    # has one, the member's cost limit, which leads the combined error. The agent's
    # limit is no node of the swarm's, so the whole error reaches the sample
    inner = token_limit(1)
    async with sample():
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(
                    limits_its_call(scripted_model(cost=1.0), inner, where),
                    limits=[cost_limit(0.5)] if member_limit else [],
                ),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    if member_limit:
        first, second = raised.value.limits
        assert (first.type, second.type) == ("cost", "token")
        assert second.source is inner
    else:
        assert raised.value.source is inner
    assert [m.status for m in ledger.members] == ["errored"]


@tool
def ask_and_stop(model: Model) -> Tool:
    async def execute() -> str:
        """Ask the model once, stopping the member on the way out."""

        # a task beside the call that stops the member when it is cancelled
        async def stop_when_cancelled() -> None:
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                raise LimitExceededError("custom", value=1, limit=1) from None

        # the call reaches the member's limit, which cancels the task beside it
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop_when_cancelled)
            await model.generate("question")
        raise AssertionError("unreachable: the task beside the call never returns")

    return execute


@agent
def asks_and_stops(model: Model, where: str) -> Agent:
    # one call of the ask_and_stop tool, in the agent's own loop or in background work
    # it starts and waits for
    async def execute(state: AgentState) -> AgentState:
        done = anyio.Event()

        async def call() -> None:
            try:
                call = ModelOutput.for_tool_call("mockllm", "ask_and_stop", {})
                await execute_tools([call.message], [ask_and_stop(model)])
            finally:
                done.set()

        if where == "foreground":
            await call()
        else:
            background(call)
            await done.wait()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["foreground", "background"])
async def test_a_members_limit_combined_with_a_stop_of_itself_is_the_members(
    where: str,
) -> None:
    # the tool call reaches the member's token limit, and the task beside it stops the
    # member as it is cancelled; Inspect's tool reduction combines the two, led by the
    # member's limit. Both are the member's, so the member ends on its limit, or its
    # background task ends alone
    stop = await run_swarm(
        swarm(
            member(
                asks_and_stops(scripted_model(), where),
                name="asker",
                limits=[token_limit(TOKENS_PER_CALL // 2)],
            ),
            channels=[],
        )
    )
    assert statuses(stop) == {
        "asker": "member_limit:token" if where == "foreground" else "submitted"
    }


@agent
def runs_a_swarm(inner: Agent, where: str, log: list[str]) -> Agent:
    # runs the inner swarm in its own loop, or in background work beside a sibling task
    # that waits for it to end; the agent then goes on
    async def execute(state: AgentState) -> AgentState:
        if where == "foreground":
            await run(inner, "inner task")
            log.append("agent continued")
            return state
        ended = anyio.Event()
        sibling_done = anyio.Event()

        async def nested() -> None:
            try:
                await run(inner, "inner task")
            finally:
                ended.set()

        async def sibling() -> None:
            await ended.wait()
            log.append("sibling finished")
            sibling_done.set()

        background(nested)
        background(sibling)
        await sibling_done.wait()
        log.append("agent continued")
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["foreground", "background"])
async def test_a_combined_limit_error_holding_a_nested_swarms_cap_is_the_outer_members(
    where: str,
) -> None:
    # one call crosses the outer member's token limit and the inner swarm's cost cap,
    # entered inside the outer member. The inner swarm does not own the outer member's
    # limit, so its member fails; the outer member owns both, and ends on its own limit,
    # or its background task ends alone while its sibling and the agent go on
    inner = swarm(
        member(generator(scripted_model(cost=1.0)), name="inner"),
        channels=[],
        budget=Budget(cost=0.5),
    )
    log: list[str] = []
    stop = await run_swarm(
        swarm(
            member(
                runs_a_swarm(inner, where, log),
                name="outer",
                limits=[token_limit(TOKENS_PER_CALL // 2)],
            ),
            channels=[],
        )
    )
    if where == "foreground":
        assert statuses(stop) == {"outer": "member_limit:token"}
        assert log == []
    else:
        assert statuses(stop) == {"outer": "submitted"}
        assert log == ["sibling finished", "agent continued"]


async def _crosses_the_cap(case: str) -> None:
    # one 50-token, $1 call that crosses the outer swarm's 25-token cap together with a
    # nested swarm's $0.50 cap or a token limit the code enters itself, or a call that
    # reaches the cap and whose error the code combines with a stop of itself, as a
    # tool call's reduction would
    model = scripted_model(cost=1.0)
    match case:
        case "nested swarm":
            inner = swarm(
                member(generator(model), name=f"inner_{uuid4().hex[:8]}"),
                channels=[],
                budget=Budget(cost=0.5),
            )
            await run(inner, "inner task")
        case "own limit":
            with token_limit(1):
                await model.generate("x")
        case _:
            assert case == "stop of itself"
            try:
                await model.generate("x")
            except LimitExceededError as ex:
                stop = LimitExceededError("custom", value=1, limit=1)
                # its fields are those of its first limit, the token cap
                combined = LimitExceededError(
                    "token",
                    value=ex.value,
                    limit=ex.limit,
                    message=ex.message,
                    source=ex.source,
                    limits=[*ex.limits, stop],
                )
                raise combined from combined.__cause__


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["controller", "verifier"])
@pytest.mark.parametrize("case", ["nested swarm", "own limit", "stop of itself"])
async def test_a_controller_or_verifier_owns_a_combined_cap_error_only_with_a_nested_swarm(
    caller: str, case: str
) -> None:
    # the outer cap leads each combined error, with the runtime lever the cap's stop
    # closed. With a nested swarm's cap, entered inside the swarm, the error is the
    # swarm's and the swarm stops on its cap; a limit the code entered itself, or its
    # stop of itself, is no one's in the swarm, so the whole error reaches the sample
    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        await _crosses_the_cap(case)
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        if caller == "controller":
            await _crosses_the_cap(case)
        control.start("submitter")
        async for _ in control.events():
            pass
        return "all_done"

    outer = swarm(
        member(generator(scripted_model(), calls=0, answer="42"), name="submitter"),
        controller=_controller(
            run_controller, f"limits_test_{caller}_{uuid4().hex[:8]}"
        ),
        channels=[],
        budget=Budget(tokens=TOKENS_PER_CALL // 2),
        result=answer_result(verifier=verifier) if caller == "verifier" else None,
    )
    if case == "nested swarm":
        async with sample() as transcript:
            await run(outer, "task")
        # the final verification, outside the cap, runs the nested swarm again, which
        # ends first
        assert swarm_events(transcript, "final")[-1].data["stop_reason"] == "swarm_cap"
        return
    with pytest.raises(LimitExceededError) as raised:
        await run_swarm(outer)
    cap, lever, other = raised.value.limits
    assert (cap.type, lever.type) == ("token", "custom")
    assert isinstance(cap.source, SwarmNode) and isinstance(lever.source, SwarmNode)
    assert other.type == ("token" if case == "own limit" else "custom")
    assert other.source is None or not isinstance(other.source, SwarmNode)


# ---------------------------------------------------------------------------
# Exhaustion: foreign errors and limits from outside the swarm


def _ledger() -> SwarmLedger:
    return SwarmLedger.model_validate(store().get(LEDGER_KEY))


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        group = cast(BaseExceptionGroup[BaseException], error)
        return [leaf for e in group.exceptions for leaf in _leaves(e)]
    return [error]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "foreign,raised_types,ended_by,status",
    [
        (["terminate"], [TerminateSampleError], None, "errored"),
        (["crash"], [RuntimeError], None, "errored"),
        # the sample limit is held and raised once the swarm has ended
        (["sample_limit"], [LimitExceededError], "sample_limit:token", None),
        # the crash is raised, and the ledger still names the held limit
        (["sample_limit", "crash"], [RuntimeError], "sample_limit:token", "errored"),
    ],
)
async def test_foreign_errors_propagate_without_the_swarms_leaves(
    foreign: list[str],
    raised_types: list[type[Exception]],
    ended_by: str | None,
    status: str | None,
) -> None:
    async with sample():
        with pytest.raises(Exception) as raised:
            await swarm(
                member(mixed(scripted_model(), foreign=foreign)),
                channels=[],
                budget=Budget(tokens=TOKENS_PER_CALL),
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    # without the cap's or a held leaf; a single leaf bare, as collect() raises it
    assert [type(e) for e in _leaves(raised.value)] == raised_types
    assert isinstance(raised.value, ExceptionGroup) == (len(raised_types) > 1)
    # the cap began a stop; only a foreign error interrupts the swarm
    interrupted = status == "errored"
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "swarm_cap",
        ended_by,
        interrupted,
    )
    assert [m.status for m in ledger.members] == [status or "sample_limit:token"]


@agent
def catcher(model: Model, caught: list[LimitExceededError]) -> Agent:
    # keeps the error its lever raised at the soft stop
    async def execute(state: AgentState) -> AgentState:
        try:
            while True:
                await model.generate(state.messages)
        except LimitExceededError as ex:
            caught.append(ex)
            raise

    return execute


@agent
def carrier(caught: list[LimitExceededError]) -> Agent:
    # raises another member's limit error in a group with a foreign one
    async def execute(state: AgentState) -> AgentState:
        while not caught:
            await anyio.sleep(0.001)
        raise ExceptionGroup("carried", [caught[0], RuntimeError("foreign")])

    return execute


@pytest.mark.anyio
async def test_the_runtime_passes_on_what_a_members_wrapper_did_not_own() -> None:
    # the carrier's wrapper owns neither leaf, so both reach the runtime, which does
    # not judge them again: the other member's lever stop propagates with the foreign
    # error
    caught: list[LimitExceededError] = []

    async def run_members(control: SwarmControl) -> StopReason:
        for m in control.members:
            control.start(m)
        return "enough"

    with pytest.raises(ExceptionGroup) as raised:
        await run_swarm(
            swarm(
                [
                    member(
                        catcher(scripted_model(Script(delay=0.001)), caught),
                        name="stopped",
                    ),
                    member(carrier(caught), name="carrier"),
                ],
                controller=_controller(run_members, "limits_test_carrier"),
                channels=[],
            )
        )
    [lever_stop] = caught
    assert lever_stop.type == "custom"
    first, second = _leaves(raised.value)
    assert first is lever_stop and str(second) == "foreign"


@agent
def interrupter() -> Agent:
    # the operator interrupts the sample, to be scored, while the member works
    async def execute(state: AgentState) -> AgentState:
        active = sample_active()
        assert active is not None
        active.interrupt("score")
        await anyio.sleep(3600)
        return state

    return execute


def _busy(limit: str, bridged: bool) -> Agent:
    # the member still working when the sample's limit or the operator ends it
    match limit:
        case "message" if bridged:
            return cli(scripted_model(Script(delay=0.01)), calls=None)
        case "message":
            return generator(scripted_model(Script(delay=0.01)), calls=None)
        case "operator":
            return interrupter()
        case _:
            return sleeper()


@pytest.mark.parametrize(
    "limit,bridged",
    [
        pytest.param("message", False, id="message"),
        # a bridged member reaches the sample's message limit as a native one does
        pytest.param("message", True, id="message-bridged"),
        pytest.param("time", False, id="time"),
        pytest.param("working", False, id="working"),
        pytest.param("operator", False, id="operator"),
    ],
)
def test_a_sample_limit_leaves_the_ledger_and_the_provisional_answer(
    tmp_path: Path, limit: str, bridged: bool
) -> None:

    async def run_members(control: SwarmControl) -> StopReason:
        control.start("early")
        async for _ in control.events():
            pass
        control.start("busy")
        # ends only when the busy member does, by the sample's message limit
        async for _ in control.events():
            pass
        return "all_done"

    task = Task(
        dataset=[Sample(input="task")],
        solver=swarm(
            [
                member(
                    generator(scripted_model(), calls=1, answer="early answer"),
                    name="early",
                ),
                member(
                    _busy(limit, bridged),
                    name="busy",
                    bridged=bridged,
                ),
            ],
            controller=_controller(
                run_members, f"limits_test_exhaustion_{limit}_{bridged}"
            ),
            channels=[],
            # a time cap above the sample's limit, which ends the swarm first
            budget=Budget(time=60) if limit == "time" else Budget(),
        ),
        message_limit=6 if limit == "message" else None,
        time_limit=1 if limit == "time" else None,
        working_limit=1 if limit == "working" else None,
    )
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path), display="none")
    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is not None and sample.limit.type == limit
    # a message limit the busy member reaches is held: the swarm stops in order and
    # its final step, which makes no model call, completes. The others cancel it, and
    # leave the provisional answer
    held = limit == "message"
    assert sample.output.completion == "early answer"
    record = _logged(sample)
    assert (record.final.member, record.final.provisional) == ("early", not held)
    # the ledger
    ledger = SwarmLedger.model_validate(sample.store[LEDGER_KEY])
    assert ledger.stop_reason == ("sample_limit" if held else None)
    assert ledger.ended_by == (
        "operator" if limit == "operator" else f"sample_limit:{limit}"
    )
    assert ledger.interrupted == (not held)
    if not held:
        assert not ledger.total_complete
    assert {m.name: m.status for m in ledger.members} == {
        "early": "submitted",
        "busy": "sample_limit:message" if held else "cancelled",
    }
    assert [
        e for e in sample.events if isinstance(e, SwarmEvent) and e.kind == "ledger"
    ]


@agent
def cleanup_crash() -> Agent:
    # works until cancelled, and its cleanup then fails
    async def execute(state: AgentState) -> AgentState:
        try:
            await anyio.sleep_forever()
        finally:
            raise RuntimeError("cleanup failed")

    return execute


@pytest.mark.anyio
async def test_a_cleanup_error_after_a_sample_limit_records_an_unknown_end() -> None:
    # the error and the sample's limit cannot be ordered from what they show, so
    # neither is recorded as the end; Inspect records the crash
    ledgers: list[SwarmLedger] = []
    # bare on asyncio, grouped with the cancellation on trio
    with pytest.raises(BaseException) as raised:
        async with sample(time=0.05):
            try:
                await swarm(
                    member(cleanup_crash()), channels=[], budget=Budget(time=60)
                )(AgentState(messages=[ChatMessageUser(content="task")]))
            finally:
                ledgers.append(_ledger())
    # the cleanup error still propagates
    assert "cleanup failed" in [str(e) for e in _leaves(raised.value)]
    [ledger] = ledgers
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        None,
        "unknown",
        True,
    )


@pytest.mark.anyio
async def test_a_cancellation_the_sample_does_not_explain_records_an_unknown_end() -> (
    None
):
    ledgers: list[SwarmLedger] = []
    async with sample():
        with anyio.move_on_after(0.01):
            try:
                await swarm(sleeper(), channels=[])(
                    AgentState(messages=[ChatMessageUser(content="task")])
                )
            finally:
                ledgers.append(_ledger())
    [ledger] = ledgers
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        None,
        "unknown",
        True,
    )


@contextmanager
def _sample_time_limit() -> Generator[Callable[[int], None]]:
    # sets the sample's time limit when called, as a live override from
    # `inspect ctl config` does, so a test orders it after its own events
    task_id = uuid4().hex
    limits = sample_limits()
    with sample_limit_override_scope(
        task_id,
        time=cast(_TimeLimit, limits.time),
        token=cast(_TokenLimit, limits.token),
        message=cast(_MessageLimit, limits.message),
    ):
        try:
            yield lambda seconds: set_sample_limit_override(
                task_id, "time_limit", seconds
            )
        finally:
            set_sample_limit_override(task_id, "time_limit", None)


@contextmanager
def _expiring_time_limit() -> Generator[Callable[[], None]]:
    # ends the sample's time limit when called, as a live override of 0 does
    with _sample_time_limit() as set_time_limit:
        yield lambda: set_time_limit(0)


async def _reach_an_owned_or_foreign_limit(model: Model, kind: str) -> None:
    # under a member token limit below one call: reach it alone, stop itself, reach it
    # and combine it with a stop of itself, run a nested swarm whose call also crosses
    # that swarm's cost cap, or call under a token limit the agent enters itself, which
    # no one in the swarm owns
    match kind:
        case "member limit":
            await model.generate("x")
        case "self stop":
            raise _self_stop()
        case "limit and stop":
            try:
                await model.generate("x")
            except LimitExceededError as ex:
                # its fields are those of its first limit, the member's token limit
                combined = LimitExceededError(
                    "token",
                    value=ex.value,
                    limit=ex.limit,
                    message=ex.message,
                    source=ex.source,
                    limits=[*ex.limits, _self_stop()],
                )
                raise combined from combined.__cause__
        case "nested swarm":
            inner = swarm(
                member(generator(model), name=f"inner_{uuid4().hex[:8]}"),
                channels=[],
                budget=Budget(cost=0.5),
            )
            await run(inner, "inner task")
        case _:
            assert kind == "foreign constituent"
            with token_limit(1):
                await model.generate("x")


@agent
def limited_cleanup(
    model: Model,
    owned: list[LimitExceededError],
    expire: Callable[[], None],
    kind: str,
    cleanup_error: bool,
    where: str,
) -> Agent:
    # reaches a limit in one task, still cleaning up when the sample's time limit
    # cancels it, while another task's cleanup fails or not; in the agent's own task
    # group or in background work the agent starts
    async def execute(state: AgentState) -> AgentState:
        cancelled = anyio.Event()

        async def limited() -> None:
            try:
                await _reach_an_owned_or_foreign_limit(model, kind)
            except LimitExceededError as ex:
                owned.append(ex)
                # the sample's time limit expires only once the limit is raised
                expire()
                raise
            finally:
                # until the sample's time limit has cancelled the other task
                with anyio.CancelScope(shield=True):
                    await cancelled.wait()

        async def other_cleanup() -> None:
            try:
                await anyio.sleep_forever()
            finally:
                cancelled.set()
                if cleanup_error:
                    raise RuntimeError("cleanup failed")

        async def both() -> None:
            async with anyio.create_task_group() as tg:
                tg.start_soon(limited)
                tg.start_soon(other_cleanup)
                await anyio.sleep_forever()

        if where == "foreground":
            await both()
        else:
            background(both)
            await anyio.sleep_forever()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind,cleanup_error,where",
    [
        ("member limit", True, "foreground"),
        ("self stop", True, "foreground"),
        ("limit and stop", True, "foreground"),
        ("limit and stop", False, "foreground"),
        ("limit and stop", True, "background"),
        ("limit and stop", False, "background"),
        ("nested swarm", True, "foreground"),
        ("nested swarm", True, "background"),
        ("foreign constituent", True, "foreground"),
        ("foreign constituent", True, "background"),
    ],
)
async def test_a_cancellation_grouped_with_errors_loses_the_swarms_leaves(
    kind: str, cleanup_error: bool, where: str
) -> None:
    # on trio the cancellation stays in the member's group. The member's wrapper
    # removes the leaves wholly its own (its limit, combined with its stop of itself
    # or a nested swarm's cap) and the agent's stop of itself, and the runtime passes
    # the rest on; a limit no one in the swarm owns keeps the whole combined leaf
    owned: list[LimitExceededError] = []
    with pytest.raises(BaseException) as raised:
        # the member ends the sample's time limit; 10 s only bounds a failing run
        async with sample(time=10):
            with _expiring_time_limit() as expire:
                await swarm(
                    member(
                        limited_cleanup(
                            scripted_model(cost=1.0),
                            owned,
                            expire,
                            kind,
                            cleanup_error,
                            where,
                        ),
                        limits=[]
                        if kind == "self stop"
                        else [token_limit(TOKENS_PER_CALL // 2)],
                    ),
                    channels=[],
                    budget=Budget(time=60),
                )(AgentState(messages=[ChatMessageUser(content="task")]))
    # the limit was raised before the sample's time limit
    [limit] = owned
    leaves = _leaves(raised.value)
    if cleanup_error:
        assert "cleanup failed" in [str(e) for e in leaves]
    else:
        # the sample's own time limit
        assert isinstance(raised.value, LimitExceededError)
        assert raised.value.type == "time"
    if kind == "foreign constituent":
        assert limit in leaves
        assert [type(e.source) for e in limit.limits] == [SwarmTokenNode, _TokenLimit]
    else:
        assert all(e is not limit for e in leaves)


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_a_controllers_refused_start_grouped_with_the_caps_error_ends_with_the_stop(
    cleanup_error: bool,
) -> None:
    # the controller's call reaches the token cap, whose stop cancels the controller's
    # task group: one task's cleanup calls start(), refused as the stop has begun, and
    # another's cleanup fails or not. The refusal and the cap's leaf leave the
    # controller's error, on trio grouped with the cancellation too; a cleanup error
    # still reaches the sample
    model = scripted_model()

    async def run_controller(control: SwarmControl) -> StopReason:
        async def start_when_cancelled() -> None:
            try:
                await anyio.sleep_forever()
            finally:
                control.start("idle")

        async def cleanup() -> None:
            try:
                await anyio.sleep_forever()
            finally:
                if cleanup_error:
                    raise RuntimeError("cleanup failed")

        async with anyio.create_task_group() as tg:
            tg.start_soon(start_when_cancelled)
            tg.start_soon(cleanup)
            await model.generate("plan")
        return "all_done"

    outer = swarm(
        member(generator(scripted_model()), name="idle"),
        controller=_controller(
            run_controller, f"limits_test_refused_{uuid4().hex[:8]}"
        ),
        channels=[],
        budget=Budget(tokens=TOKENS_PER_CALL // 2),
    )
    if not cleanup_error:
        stop = await run_swarm(outer)
        assert stop.reason == "swarm_cap"
        return
    with pytest.raises(BaseException) as raised:
        await run_swarm(outer)
    assert [str(e) for e in _leaves(raised.value)] == ["cleanup failed"]


@agent
def leaves_work_that_stops_itself() -> Agent:
    # submits while its background work runs a task group whose child stops itself as
    # the drain cancels it
    async def execute(state: AgentState) -> AgentState:
        async def stops_when_cancelled() -> None:
            try:
                await anyio.sleep_forever()
            finally:
                raise _self_stop()

        async def work() -> None:
            async with anyio.create_task_group() as tg:
                tg.start_soon(stops_when_cancelled)
                await anyio.sleep_forever()

        background(work)
        state.output = ModelOutput.from_content("mockllm", "answer")
        return state

    return execute


@pytest.mark.anyio
async def test_background_work_cancelled_beside_its_stop_of_itself_is_counted(
    anyio_backend: str,
) -> None:
    # the drain cancels the work, and the owner removes the child's stop of itself
    # from the work's group. Trio keeps the cancellation beside it, which is counted,
    # so the totals are not complete; asyncio's group holds the stop alone
    async with sample():
        await swarm(
            member(leaves_work_that_stops_itself()),
            channels=[],
            budget=Budget(grace=0.01),
        )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    [line] = ledger.members
    assert line.status == "submitted"
    cancelled = 1 if anyio_backend == "trio" else 0
    assert (line.background_started, line.background_cancelled) == (1, cancelled)
    assert ledger.total_complete is (cancelled == 0)


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["controller", "verifier"])
async def test_a_cancellation_grouped_with_errors_loses_the_caps_leaf(
    caller: str,
) -> None:
    # the controller's or the live verifier's call reaches the swarm's token cap, whose
    # stop cancels it (the verifier at the hard stop) while its other task's cleanup
    # fails: its wrapper removes the cap's leaf, and the cleanup error alone reaches
    # the sample
    owned: list[LimitExceededError] = []

    async def reach_the_cap() -> None:
        await limited_cleanup(
            scripted_model(), owned, lambda: None, "member limit", True, "foreground"
        )(AgentState(messages=[]))

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        await reach_the_cap()
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        if caller == "controller":
            await reach_the_cap()
        control.start("submitter")
        async for _ in control.events():
            pass
        return "all_done"

    with pytest.raises(BaseException) as raised:
        await run_swarm(
            swarm(
                member(
                    generator(scripted_model(), calls=0, answer="42"),
                    name="submitter",
                ),
                controller=_controller(
                    run_controller, f"limits_test_grouped_{uuid4().hex[:8]}"
                ),
                channels=[],
                # the stop cancels a live verifier once its grace has run out
                budget=Budget(tokens=TOKENS_PER_CALL // 2, grace=0.05),
                result=answer_result(verifier=verifier)
                if caller == "verifier"
                else None,
            )
        )
    [cap] = owned
    assert isinstance(cap.source, SwarmNode)
    leaves = _leaves(raised.value)
    assert [str(e) for e in leaves] == ["cleanup failed"]


def test_the_swarms_messages_stay_within_a_small_sample_message_limit(
    tmp_path: Path,
) -> None:
    # each member's conversation fits the limit: the input, its preamble and two
    # replies; all three together, or with the swarm's, would not
    task = Task(
        dataset=[Sample(input="task")],
        solver=swarm(
            member(generator, args={"model": scripted_model(), "calls": 2}, count=3),
            channels=[],
        ),
        message_limit=5,
    )
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path), display="none")
    assert log.samples is not None
    [sample] = log.samples
    assert sample.limit is None
    assert [m.role for m in sample.messages] == ["user", "assistant"]


@pytest.mark.anyio
async def test_the_ledger_is_written_after_the_final_step() -> None:
    # so that the final meter it reports covers the final step
    stop = await run_swarm(swarm(generator(scripted_model()), channels=[]))
    kinds = [e.kind for e in stop.transcript.events if isinstance(e, SwarmEvent)]
    assert kinds[-4:] == ["final", "result_record", "metrics", "ledger"]


@tool
def ask(model: Model, suspended: bool = False) -> Tool:
    async def execute() -> str:
        """Ask the model once."""
        with suspend_token_limit() if suspended else nullcontext():
            return (await model.generate("question")).completion

    return execute


async def call_ask(model: Model, suspended: bool) -> ChatMessageTool:
    # one call of the ask tool: a limit the call does not own leaves it, as Inspect
    # raises it to that limit's owner
    call = ModelOutput.for_tool_call("mockllm", "ask", {})
    result = await execute_tools([call.message], [ask(model, suspended)])
    [reply] = result.messages
    assert isinstance(reply, ChatMessageTool)
    return reply


@agent
def asker(
    model: Model, suspended: bool = False, release: anyio.Event | None = None
) -> Agent:
    # its last act is a tool call; it sets `release` once the call has ended, however
    async def execute(state: AgentState) -> AgentState:
        try:
            state.messages.append(await call_ask(model, suspended))
        finally:
            if release is not None:
                release.set()
        return state

    return execute


# Caps a single 50-token, $1 call reaches, and budgets it stays within.
_CAP_CASES = {
    "token cap": (Budget(tokens=TOKENS_PER_CALL // 2, grace=0.05), False),
    "cost cap": (Budget(cost=0.5, grace=0.05), False),
    "cost cap, suspended": (Budget(cost=0.5, grace=0.05), True),
    "below the caps": (Budget(tokens=10 * TOKENS_PER_CALL, cost=10.0), False),
}


def _waiting_sibling() -> tuple[Agent, anyio.Event, Model]:
    # a priced sibling whose call is held until the gate is set, so it is still in flight
    # when a stop's grace ends if nothing sets it, and a $1 model for the call that
    # reaches the cap, whose calls start only once the sibling's call is in flight
    gate = anyio.Event()
    script = Script(gate=gate)
    model = scripted_model(Script(after=script), cost=1.0)
    return generator(scripted_model(script, cost=0.0)), gate, model


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case", [*_CAP_CASES, "member limit"], ids=lambda c: c.replace(" ", "-")
)
async def test_a_limit_reached_in_a_members_tool_call_ends_the_member_at_once(
    case: str,
) -> None:
    # the tool call does not own the cap or the member's limit, so Inspect raises it out
    # of the call and the member ends on it, with no further turn
    budget, suspended = _CAP_CASES.get(case, (Budget(), False))
    capped = case not in ("below the caps", "member limit")
    limits = [token_limit(TOKENS_PER_CALL // 2)] if case == "member limit" else []
    # uncapped, the sibling is released once the asker's tool call has ended
    sibling, gate, model = _waiting_sibling()
    stop = await run_swarm(
        swarm(
            [
                member(
                    asker(model, suspended, release=None if capped else gate),
                    name="asker",
                    limits=limits,
                ),
                member(sibling, name="sibling"),
            ],
            controller=leaderless(stop="end"),
            channels=[],
            budget=budget,
        )
    )
    if case == "member limit":
        assert stop.reason == "all_done"
        assert statuses(stop) == {
            "asker": "member_limit:token",
            "sibling": "submitted",
        }
    elif not capped:
        assert stop.reason == "all_done"
        assert statuses(stop) == {"asker": "submitted", "sibling": "submitted"}
    else:
        assert stop.reason == "swarm_cap"
        assert statuses(stop) == {"asker": "swarm_cap", "sibling": "cancelled"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    ["token cap", "cost cap", "below the caps"],
    ids=lambda c: c.replace(" ", "-"),
)
async def test_a_cap_reached_in_a_controllers_tool_call_stops_the_swarm(
    case: str,
) -> None:
    budget, suspended = _CAP_CASES[case]
    errors: list[str | None] = []
    sibling, gate, model = _waiting_sibling()

    async def run(control: SwarmControl) -> StopReason:
        control.start("sibling")
        reply = await call_ask(model, suspended)
        errors.append(reply.error.type if reply.error is not None else None)
        if case == "below the caps":
            gate.set()
        async for _ in control.events():
            pass
        return "all_done"

    stop = await run_swarm(
        swarm(
            member(sibling, name="sibling"),
            controller=_controller(
                run, f"limits_test_controller_tool_{case.replace(' ', '_')}"
            ),
            channels=[],
            budget=budget,
        )
    )
    if case == "below the caps":
        assert (stop.reason, errors) == ("all_done", [None])
        assert statuses(stop) == {"sibling": "submitted"}
    else:
        assert stop.reason == "swarm_cap"
        assert statuses(stop) == {"sibling": "cancelled"}


@pytest.mark.anyio
@pytest.mark.parametrize("form", ["built", "factory"])
@pytest.mark.parametrize("priced", ["name", "canonical"])
async def test_the_cost_check_looks_a_model_up_as_metering_does(
    form: str, priced: str
) -> None:
    # a live model (a factory's arg) is found under its name or its canonical name, as
    # metering finds it; a built member's model is known only by its logged name
    model = get_model(f"mockllm/m-{uuid4().hex}", memoize=False)
    assert model.canonical_name() != str(model)
    set_model_info(
        str(model) if priced == "name" else model.canonical_name(),
        ModelInfo(
            cost=ModelCost(input=0, output=1, input_cache_write=0, input_cache_read=0)
        ),
    )
    record = (
        member(generator(model))
        if form == "built"
        else member(generator, args={"model": model})
    )
    agent_swarm = swarm(record, channels=[], budget=Budget(cost=10.0))
    if form == "built" and priced == "canonical":
        with pytest.raises(PrerequisiteError, match="use the member's factory form"):
            await run_swarm(agent_swarm)
    else:
        stop = await run_swarm(agent_swarm)
        assert statuses(stop) == {"generator": "submitted"}


@pytest.mark.anyio
@pytest.mark.parametrize("form", ["built", "factory"])
@pytest.mark.parametrize(
    "budget, sample_cost",
    [
        pytest.param(Budget(cost=10.0), None, id="swarm-cap"),
        # no swarm cap, but the sample's cost limit would never see an unpriced call
        pytest.param(Budget(derive=False), 10.0, id="sample-limit"),
    ],
)
async def test_the_cost_check_refuses_an_unpriced_model(
    form: str, budget: Budget, sample_cost: float | None
) -> None:
    script = Script()
    model = scripted_model(script)
    record = (
        member(generator(model))
        if form == "built"
        else member(generator, args={"model": model})
    )
    with pytest.raises(PrerequisiteError, match="Missing cost data"):
        await run_swarm(swarm(record, channels=[], budget=budget), cost=sample_cost)
    assert script.calls == 0


@pytest.mark.anyio
async def test_an_unpriced_call_under_a_member_cost_limit_fails_the_swarm() -> None:
    # no swarm cap or sample cost limit, so the start check does not apply; Inspect
    # refuses the call before dispatch, and the error is not a limit, so it is foreign
    script = Script()
    async with sample():
        with pytest.raises(UnmeteredCallError):
            await swarm(
                member(generator(scripted_model(script)), limits=[cost_limit(1.0)]),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    assert script.calls == 0
    assert [m.status for m in ledger.members] == ["errored"]


@agent
def default_model_generator(model: str = "mockllm/unpriced-default") -> Agent:
    # a factory whose model has a default other than None, which no registered agent has
    return generator(get_model(model, memoize=False))


@pytest.mark.anyio
@pytest.mark.parametrize("form", ["built", "factory"])
@pytest.mark.parametrize("model", ["default", "explicit"])
async def test_the_cost_check_refuses_a_member_using_its_default_model(
    form: str, model: str
) -> None:
    args = {"model": str(scripted_model(cost=1.0))} if model == "explicit" else {}
    record = (
        member(default_model_generator(**args))
        if form == "built"
        else member(default_model_generator, args=args)
    )
    agent_swarm = swarm(record, channels=[], budget=Budget(cost=10.0))
    if model == "default":
        with pytest.raises(PrerequisiteError, match="default of its model parameter"):
            await run_swarm(agent_swarm)
    else:
        stop = await run_swarm(agent_swarm)
        assert statuses(stop) == {"default_model_generator": "submitted"}


@agent
def delegator(model: Agent | Model) -> Agent:
    # react's model may be an agent it delegates its calls to
    if isinstance(model, Model):
        return generator(model)
    return model


@pytest.mark.anyio
@pytest.mark.parametrize("form", ["built", "factory"])
@pytest.mark.parametrize("model", ["agent", "model"])
async def test_the_cost_check_refuses_a_model_argument_it_cannot_price(
    form: str, model: str
) -> None:
    priced = scripted_model(cost=1.0)
    args = {"model": generator(priced) if model == "agent" else priced}
    record = (
        member(delegator(**args)) if form == "built" else member(delegator, args=args)
    )
    agent_swarm = swarm(record, channels=[], budget=Budget(cost=10.0))
    if model == "agent":
        with pytest.raises(PrerequisiteError, match="not a model name or Model"):
            await run_swarm(agent_swarm)
    else:
        stop = await run_swarm(agent_swarm)
        assert statuses(stop) == {"delegator": "submitted"}


# ---------------------------------------------------------------------------
# Splits


@pytest.mark.anyio
@pytest.mark.parametrize(
    "budget, sample_tokens, calls",
    [
        # 100 tokens each
        (Budget(tokens=6 * TOKENS_PER_CALL, split="equal"), None, (1, 2, 2)),
        # the same cap derived from the sample's token limit
        (Budget(reserve=0.0, split="equal"), 6 * TOKENS_PER_CALL, (1, 2, 2)),
        # 100, 100 and 200 tokens
        (Budget(tokens=8 * TOKENS_PER_CALL, split=(1, 1, 2)), None, (1, 2, 4)),
        # $2, $2 and $8, at $1 a call
        (Budget(cost=12.0, split=(1, 1, 4)), None, (1, 2, 8)),
        # the same with weights large enough to overflow cap * weight
        (Budget(cost=12.0, split=(2.0**1020, 2.0**1020, 2.0**1022)), None, (1, 2, 8)),
    ],
)
async def test_members_stop_on_their_own_shares(
    budget: Budget, sample_tokens: int | None, calls: tuple[int, int, int]
) -> None:
    # "quitter" answers after one call and leaves the rest of its share unused; the
    # spenders generate until stopped, and neither gets what quitter left
    names = ["quitter", "spender-1", "spender-2"]
    scripts = [Script() for _ in names]
    stop = await run_swarm(
        swarm(
            [
                member(
                    generator(
                        scripted_model(script, cost=1.0),
                        calls=1 if name == "quitter" else None,
                    ),
                    name=name,
                )
                for name, script in zip(names, scripts, strict=True)
            ],
            controller=leaderless(stop="end"),
            channels=[],
            budget=budget,
        ),
        tokens=sample_tokens,
    )
    assert stop.reason == "all_done"
    assert statuses(stop) == {
        "quitter": "submitted",
        "spender-1": "share",
        "spender-2": "share",
    }
    assert tuple(script.calls for script in scripts) == calls


@pytest.mark.anyio
async def test_the_swarm_cap_wins_over_a_share_reached_at_the_same_check() -> None:
    # two members, each with half the cap; the second reaches its share and the cap
    # together, and the cap stops the swarm
    async def run(control: SwarmControl) -> StopReason:
        for m in control.members:
            control.start(m)
            async for _ in control.events():
                pass
        return "all_done"

    stop = await run_swarm(
        swarm(
            member(generator, args={"model": scripted_model(), "calls": None}, count=2),
            controller=_controller(run, "limits_test_staged_shares"),
            channels=[],
            budget=Budget(tokens=4 * TOKENS_PER_CALL, split="equal"),
        )
    )
    assert stop.reason == "swarm_cap"
    assert statuses(stop) == {"generator-1": "share", "generator-2": "swarm_cap"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "budget, match",
    [
        # the sample has no cost or token limit to derive a cap from
        (Budget(split="equal"), "neither"),
        (Budget(tokens=1, split="equal"), "token cap of 1 .* 2 members"),
        (Budget(tokens=300, split=(1, 2, 3)), "3 weights but the swarm has 2 members"),
    ],
)
async def test_a_split_the_swarm_cannot_make_is_refused_at_start(
    budget: Budget, match: str
) -> None:
    members = member(generator, args={"model": scripted_model()}, count=2)
    agent_swarm = swarm(members, channels=[], budget=budget)
    with pytest.raises(ValueError, match=match):
        await run_swarm(agent_swarm)


# ---------------------------------------------------------------------------
# Bridged members


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,budget,expected",
    [
        pytest.param([], Budget(tokens=TOKENS_PER_CALL // 2), "swarm_cap", id="cap"),
        pytest.param(
            [token_limit(TOKENS_PER_CALL // 2)],
            Budget(),
            "member_limit:token",
            id="member-limit",
        ),
        # a 30-token share each, below the 60-token cap
        pytest.param([], Budget(tokens=60, split="equal"), "share", id="share"),
        pytest.param([], Budget(), "submitted", id="control"),
    ],
)
async def test_a_bridged_member_ends_with_a_native_members_status(
    limits: list[Limit], budget: Budget, expected: str
) -> None:
    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        async for _ in control.events():
            pass
        return "all_done"

    # a split needs a second member, which is never started
    sibling = [member(sleeper(), name="sibling")] if budget.split != "pool" else []
    stop = await run_swarm(
        swarm(
            [
                member(cli(scripted_model(), calls=2), bridged=True, limits=limits),
                *sibling,
            ],
            controller=_controller(
                run, f"limits_test_bridged_{expected.replace(':', '_')}"
            ),
            channels=[],
            budget=budget,
        )
    )
    assert statuses(stop) == {"cli": expected} | {m.name: None for m in sibling}
    line = next(m for m in _written_ledger(stop.transcript).members if m.name == "cli")
    # the limit was raised, as for a native member, not met by cancelling the member
    assert line.bridged and not line.cancelled


@pytest.mark.anyio
async def test_a_bridged_members_call_in_flight_at_a_soft_stop_completes() -> None:
    gate = anyio.Event()
    script = Script(gate=gate)

    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        while script.started < 1:
            await anyio.sleep(0)
        # released as the stop begins: the call in flight completes
        gate.set()
        return "enough"

    stop = await run_swarm(
        swarm(
            member(cli(scripted_model(script), calls=None), bridged=True),
            controller=_controller(run, "limits_test_bridged_soft_stop"),
            channels=[],
        )
    )
    assert statuses(stop) == {"cli": "stopped"}
    # the call in flight completed and was recorded; the next was refused
    assert (script.started, script.calls) == (1, 1)
    [line] = _written_ledger(stop.transcript).members
    assert not line.cancelled
    assert (line.calls.calls, line.calls.errored) == (1, 0)
    assert line.meter.usage.total_tokens == TOKENS_PER_CALL


@pytest.mark.anyio
async def test_overlapping_bridged_calls_keep_a_sample_limit_after_a_cap() -> None:
    gate = anyio.Event()
    script = Script(gate=gate)

    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        while script.started < 2:
            await anyio.sleep(0)
        # both calls are in flight: the first reply reaches the cap, the second the
        # sample's token limit
        gate.set()
        async for _ in control.events():
            pass
        return "all_done"

    async with sample(tokens=TOKENS_PER_CALL * 3 // 2):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(
                    cli(scripted_model(script), requests=2), name="cli", bridged=True
                ),
                controller=_controller(run, "limits_test_bridged_overlap"),
                channels=[],
                budget=Budget(tokens=TOKENS_PER_CALL // 2),
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    assert script.calls == 2
    assert (raised.value.type, raised.value.limit) == (
        "token",
        TOKENS_PER_CALL * 3 // 2,
    )
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "swarm_cap",
        "sample_limit:token",
        False,
    )
    [line] = ledger.members
    # the sample limit it raised is held, as for a native member
    assert line.bridged and line.status == "sample_limit:token"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,budget,caller,sample_tokens,status,stop_reason,error",
    [
        # a cap in either tree is entered before the member's limits, so it leads
        pytest.param(
            [cost_limit(0.5)],
            Budget(tokens=TOKENS_PER_CALL),
            None,
            None,
            "swarm_cap",
            "swarm_cap",
            None,
            id="cost-then-token-cap",
        ),
        pytest.param(
            [token_limit(TOKENS_PER_CALL // 2)],
            Budget(cost=1.0),
            None,
            None,
            "swarm_cap",
            "swarm_cap",
            None,
            id="token-then-cost-cap",
        ),
        pytest.param(
            [cost_limit(0.5)],
            Budget(cost=1.0),
            None,
            None,
            "swarm_cap",
            "swarm_cap",
            None,
            id="cost-then-cost-cap",
        ),
        # the caller's token limit, entered before the swarm, leads: the error is
        # foreign, and reaches the caller's run(), while the cap still stops the swarm
        pytest.param(
            [cost_limit(0.5)],
            Budget(cost=1.0),
            TOKENS_PER_CALL,
            None,
            "errored",
            "swarm_cap",
            "token",
            id="cost-then-caller-token",
        ),
        # a sample limit, entered first, leads too, and is held: the swarm stops on it
        pytest.param(
            [cost_limit(0.5)],
            Budget(derive=False),
            None,
            TOKENS_PER_CALL,
            "sample_limit:token",
            "sample_limit",
            "token",
            id="cost-then-sample-token",
        ),
    ],
)
async def test_a_bridged_members_kept_limits_combine(
    limits: list[Limit],
    budget: Budget,
    caller: int | None,
    sample_tokens: int | None,
    status: str,
    stop_reason: str,
    error: str | None,
) -> None:
    # Inspect's bridge keeps every limit a member reaches and raises them as one error,
    # led by the earliest entered (design/swarm-limits.md, Bridged members). The
    # member's one $1, 50-token call crosses its own limit; its retry finds a second
    # limit reached, at equality.
    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("cli")
        async for _ in control.events():
            pass
        return "all_done"

    agent_swarm = swarm(
        member(
            cli(scripted_model(cost=1.0), retries=1),
            name="cli",
            bridged=True,
            limits=limits,
        ),
        controller=_controller(run_controller, f"limits_test_kept_{uuid4().hex}"),
        channels=[],
        budget=budget,
    )
    # as the sample's solvers run, when its limits are the roots of the limit trees
    async with sample(tokens=sample_tokens):
        raised: LimitExceededError | None
        try:
            with sentinel_solving():
                # a limit is entered once, so each backend's run makes its own
                caller_limits: list[Limit] = (
                    [] if caller is None else [token_limit(caller)]
                )
                _, raised = await run(agent_swarm, "task", limits=caller_limits)
        except LimitExceededError as ex:
            raised = ex
        ledger = _ledger()
    assert (raised.type if raised is not None else None) == error
    assert ledger.stop_reason == stop_reason
    [line] = ledger.members
    assert line.bridged and line.status == status


@agent
def cost_suspended(inner: Agent) -> Agent:
    # runs `inner` with cost metering suspended
    async def execute(state: AgentState) -> AgentState:
        with suspend_cost_limit():
            return await inner(state)

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("suspended", [False, True])
async def test_a_stop_leads_a_bridged_members_kept_token_error(
    suspended: bool,
) -> None:
    # the member's first call crosses its token limit, which the bridge keeps; the
    # controller then closes the member's lever before the CLI retries. The lever,
    # entered before the member's limits, leads the kept limits through whichever of
    # its gates raises, so the member ends stopped
    replied = anyio.Event()
    resume = anyio.Event()
    script = Script()

    async def before_retry() -> None:
        replied.set()
        await resume.wait()

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("cli")
        await replied.wait()
        control.member("cli").end(origin="test")
        resume.set()
        async for _ in control.events():
            pass
        return "all_done"

    agent_cli = cli(scripted_model(script), retries=1, before_retry=before_retry)
    stop = await run_swarm(
        swarm(
            member(
                cost_suspended(agent_cli) if suspended else agent_cli,
                name="cli",
                bridged=True,
                limits=[token_limit(TOKENS_PER_CALL // 2)],
            ),
            controller=_controller(run_controller, f"limits_test_stop_{uuid4().hex}"),
            channels=[],
        )
    )
    assert statuses(stop) == {"cli": "stopped"}
    # the retry made no call
    assert script.calls == 1


# what one native compaction of the cli's conversation uses
COMPACTION_TOKENS = 30


@pytest.mark.anyio
async def test_a_bridged_cli_cancelled_before_it_delivers_its_limit_keeps_it_held() -> (
    None
):
    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        async for _ in control.events():
            pass
        return "all_done"

    async with sample(tokens=TOKENS_PER_CALL // 2):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                # after the limit's error reply, the CLI never exits, so the bridge
                # never raises the limit it kept
                member(
                    cli(scripted_model(), calls=None, before_retry=anyio.sleep_forever),
                    name="cli",
                    bridged=True,
                ),
                controller=_controller(run, "limits_test_bridged_never_exits"),
                channels=[],
                budget=Budget(grace=0.05),
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    assert (raised.value.type, raised.value.limit) == ("token", TOKENS_PER_CALL // 2)
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "sample_limit",
        "sample_limit:token",
        False,
    )
    [line] = ledger.members
    assert line.bridged and line.status == "cancelled"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,budget,expected,generations",
    [
        # the first request's compaction crosses each token limit, so it makes no
        # generation
        pytest.param([], Budget(tokens=25), "swarm_cap", 0, id="cap"),
        # a 25-token share each
        pytest.param([], Budget(tokens=50, split="equal"), "share", 0, id="share"),
        pytest.param(
            [token_limit(25)], Budget(), "member_limit:token", 0, id="member-token"
        ),
        # the member's two input messages fill it; the bridge tracking the first
        # request's reply exceeds it
        pytest.param(
            [message_limit(2)],
            Budget(),
            "member_limit:message",
            1,
            id="member-message",
        ),
    ],
)
async def test_a_retrying_bridged_member_spends_nothing_after_its_limit(
    monkeypatch: pytest.MonkeyPatch,
    limits: list[Limit],
    budget: Budget,
    expected: str,
    generations: int,
) -> None:
    script = Script()
    model = scripted_model(script)
    compactions = 0

    async def compact(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage]:
        nonlocal compactions
        compactions += 1
        usage = ModelUsage(
            input_tokens=10, output_tokens=20, total_tokens=COMPACTION_TOKENS
        )
        return [ChatMessageUser(content="compacted")], usage

    # the mock model compacts natively
    monkeypatch.setattr(model.api, "compact", compact)

    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        async for _ in control.events():
            pass
        return "all_done"

    # a split needs a second member, which is never started
    sibling = [member(sleeper(), name="sibling")] if budget.split != "pool" else []
    stop = await run_swarm(
        swarm(
            [
                member(
                    cli(
                        model,
                        calls=None,
                        compaction=CompactionNative(threshold=3),
                        retries=2,
                    ),
                    name="cli",
                    bridged=True,
                    limits=limits,
                ),
                *sibling,
            ],
            controller=_controller(
                run, f"limits_test_bridged_retry_{expected.replace(':', '_')}"
            ),
            channels=[],
            budget=budget,
        )
    )
    assert statuses(stop)["cli"] == expected
    # the CLI's two retries after the limit's error reply made no model call:
    # neither a compaction nor a generation
    assert (compactions, script.calls) == (1, generations)
    line = next(m for m in _written_ledger(stop.transcript).members if m.name == "cli")
    assert line.meter.usage.total_tokens == (
        COMPACTION_TOKENS + generations * TOKENS_PER_CALL
    )


# one $2 call against a $1.50 sample cost limit
CALL_COST = 2.0


@pytest.mark.anyio
@pytest.mark.parametrize("bridged", [False, True], ids=["native", "bridged"])
@pytest.mark.parametrize(
    "budget,limits,sample_cost,soft_stop,raised,status,ended_by",
    [
        # under derive=False the sample's cost limit raises ahead of each swarm node,
        # and is held
        pytest.param(
            Budget(derive=False),
            [cost_limit(1.0)],
            1.5,
            False,
            True,
            "sample_limit:cost",
            "sample_limit:cost",
            id="member",
        ),
        pytest.param(
            Budget(cost=1.0, derive=False),
            [],
            1.5,
            False,
            True,
            "sample_limit:cost",
            "sample_limit:cost",
            id="cap",
        ),
        # a $0.70 share each
        pytest.param(
            Budget(cost=1.4, split="equal", derive=False),
            [],
            1.5,
            False,
            True,
            "sample_limit:cost",
            "sample_limit:cost",
            id="share",
        ),
        # the lever closes while the call is in flight
        pytest.param(
            Budget(derive=False),
            [],
            1.5,
            True,
            True,
            "sample_limit:cost",
            "sample_limit:cost",
            id="lever",
        ),
        # controls: a call below the sample's limit, and derived caps (the call that
        # reaches the $1.425 cap reaches the sample's limit too, which raises as well)
        pytest.param(
            Budget(derive=False),
            [cost_limit(1.0)],
            3.0,
            False,
            False,
            "member_limit:cost",
            None,
            id="below-sample",
        ),
        pytest.param(
            Budget(),
            [cost_limit(1.0)],
            1.5,
            False,
            True,
            "sample_limit:cost",
            "sample_limit:cost",
            id="derived",
        ),
    ],
)
async def test_without_derived_caps_a_sample_cost_limit_raises_ahead_of_a_swarm_node(
    bridged: bool,
    budget: Budget,
    limits: list[Limit],
    sample_cost: float,
    soft_stop: bool,
    raised: bool,
    status: str,
    ended_by: str | None,
) -> None:
    gate = anyio.Event()
    script = Script(gate=gate)
    model = scripted_model(script, cost=CALL_COST)

    async def run(control: SwarmControl) -> StopReason:
        control.start("agent")
        while script.started < 1:
            await anyio.sleep(0)
        gate.set()
        if soft_stop:
            # released as the stop begins: the call in flight completes
            return "enough"
        async for _ in control.events():
            pass
        return "all_done"

    agent = cli(model, calls=None) if bridged else generator(model, calls=None)
    # a split needs a second member, which is never started; a cost cap needs its model's price
    sibling = (
        [member(generator(scripted_model(cost=CALL_COST)), name="sibling")]
        if budget.split != "pool"
        else []
    )
    errors: list[LimitExceededError] = []
    async with sample(cost=sample_cost):
        try:
            await swarm(
                [
                    member(agent, name="agent", bridged=bridged, limits=limits),
                    *sibling,
                ],
                controller=_controller(run, f"limits_test_sample_cost_{uuid4().hex}"),
                channels=[],
                budget=budget,
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        except LimitExceededError as error:
            errors.append(error)
        ledger = _ledger()
    assert [e.type for e in errors] == (["cost"] if raised else [])
    assert script.calls == 1
    assert ledger.ended_by == ended_by
    line = next(m for m in ledger.members if m.name == "agent")
    assert (line.bridged, line.status) == (bridged, status)


@pytest.mark.anyio
async def test_queued_bridged_requests_make_no_call_after_a_kept_turn_limit() -> None:
    # three requests pass the bridge's entry check and wait for the model's one
    # connection; the first generation reaches the member's turn limit, and the others
    # are refused before they reach the provider
    script = Script()
    model = get_model(
        f"mockllm/m-{uuid4().hex}",
        memoize=False,
        custom_outputs=script,
        config=GenerateConfig(max_connections=1),
    )

    async def run(control: SwarmControl) -> StopReason:
        control.start("cli")
        async for _ in control.events():
            pass
        return "all_done"

    stop = await run_swarm(
        swarm(
            member(
                cli(model, requests=3),
                name="cli",
                bridged=True,
                limits=[turn_limit(1)],
            ),
            controller=_controller(run, "limits_test_bridged_queued_turn"),
            channels=[],
        )
    )
    assert statuses(stop) == {"cli": "member_limit:turn"}
    assert script.calls == 1
    [line] = _written_ledger(stop.transcript).members
    assert line.meter.usage.total_tokens == TOKENS_PER_CALL


# ---------------------------------------------------------------------------
# Held sample limits


@agent
def calls_in_background(model: Model) -> Agent:
    # generates once, then once more in background work it waits for
    async def execute(state: AgentState) -> AgentState:
        state.output = await model.generate(state.messages)
        done = anyio.Event()

        async def call() -> None:
            try:
                await model.generate("x")
            finally:
                done.set()

        background(call)
        await done.wait()
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize(
    "where,kind,status,provisional",
    [
        # the sample's turn limit of 1, reached by the member's first call, refuses the
        # next call anywhere: in the member's own loop, its background work, the
        # controller, the verifier, or the final step's synthesize
        ("member", "turn", "sample_limit:turn", False),
        ("background", "turn", "submitted", False),
        ("controller", "turn", "submitted", False),
        ("verifier", "turn", "submitted", True),
        ("synthesize", "turn", "submitted", True),
        # the sample's message limit of 1, which the member's own message limit
        # replaces for its conversation, is reached when the final step sets the
        # swarm's conversation
        ("finalise", "message", "submitted", True),
    ],
)
async def test_a_sample_limit_is_held_where_it_is_met(
    where: str, kind: str, status: str, provisional: bool
) -> None:
    # neither limit is watched: the site that meets the error holds it, the swarm stops
    # in order, and raises the error unchanged once its record and ledger are written
    model = scripted_model()

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        await model.generate("check")
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("member")
        async for _ in control.events():
            pass
        if where == "controller":
            await model.generate("decide")
        return "all_done"

    agent = (
        calls_in_background(model)
        if where == "background"
        else generator(model, calls=2 if where == "member" else 1, answer="42")
    )

    @swarm_controller(name=f"limits_test_held_{where}_{uuid4().hex[:8]}")
    def held_controller() -> Controller:
        return Controller(
            run_controller,
            final=synthesize(model=model) if where == "synthesize" else None,
        )

    agent_swarm = swarm(
        member(
            agent,
            name="member",
            limits=[message_limit(10)] if where == "finalise" else [],
        ),
        controller=held_controller(),
        channels=[],
        result=answer_result(verifier=verifier if where == "verifier" else None),
    )
    async with sample(
        turns=1 if kind == "turn" else None, messages=1 if kind == "message" else None
    ):
        with pytest.raises(LimitExceededError) as raised:
            await agent_swarm(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
        record = _transcript_result(store())
    assert raised.value.source is (roots.turn if kind == "turn" else roots.message)
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        # the controller's stop came before the final step
        "all_done" if where in ("synthesize", "finalise") else "sample_limit",
        f"sample_limit:{kind}",
        False,
    )
    assert [m.status for m in ledger.members] == [status]
    assert record is not None and record.final.provisional == provisional
    if where == "verifier":
        assert record.members[0].verdict is None


class _TaskGroup(BaseExceptionGroup[BaseException]):
    # a group of exceptions that is not an ExceptionGroup, as only task code builds
    pass


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["member", "controller", "verifier"])
async def test_a_task_built_group_of_only_a_sample_limit_is_refused(where: str) -> None:
    # the sample's turn limit of 0 refuses the call, and task code raises the error in
    # a group of its own class: the swarm holds the limit and fails with a clear error
    model = scripted_model()

    async def call() -> None:
        try:
            await model.generate("x")
        except LimitExceededError as ex:
            raise _TaskGroup("task", [ex]) from None

    @agent
    def regroups() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            await call()
            return state

        return execute

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        await call()
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("member")
        async for _ in control.events():
            pass
        if where == "controller":
            await call()
        return "all_done"

    async with sample(turns=0):
        with pytest.raises(TypeError, match="_TaskGroup holding only limit errors"):
            await swarm(
                member(
                    regroups() if where == "member" else generator(model, calls=0),
                    name="member",
                ),
                controller=_controller(run_controller, f"limits_test_{uuid4().hex}"),
                channels=[],
                result=answer_result(
                    verifier=verifier if where == "verifier" else None
                ),
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    assert ledger.ended_by == "sample_limit:turn"


@pytest.mark.anyio
@pytest.mark.parametrize("raised", ["bare", "grouped", "mixed", "cancelled"])
@pytest.mark.parametrize("persistent", [False, True], ids=["one-shot", "persistent"])
async def test_a_sample_limit_the_answer_key_reaches_is_held(
    persistent: bool, raised: str
) -> None:
    # the key builds a state of more messages than the sample's limit, which the
    # member's conversation stays under, and raises the limit's error alone, in a group,
    # or in a group with an error of its own or a cancellation: the swarm holds the
    # limit, and stops in order, runs its final step and raises it once its record and
    # ledger are written, unless the key's own error fails the sample. The cancellation
    # is raised alone: it ends a persistent member, whose loop runs the key, `cancelled`,
    # and is a cancellation like any other in a one-shot member's task
    cancellation: list[BaseException] = []

    def key(completion: str) -> str | None:
        try:
            AgentState(messages=[ChatMessageUser(content="m")] * 9)
        except LimitExceededError as ex:
            if raised == "bare":
                raise
            if raised == "cancelled":
                raise BaseExceptionGroup("key", [ex, *cancellation]) from None
            others: list[Exception] = []
            if raised == "mixed":
                own = ValueError("no key")
                # as if raised while handling it, which a raise of the error while
                # handling the group would replace
                own.__context__ = ConnectionError("underlying")
                others.append(own)
            raise ExceptionGroup("key", [ex, *others]) from None
        return completion

    async def run_controller(control: SwarmControl) -> StopReason:
        # a real cancellation, for the key to raise
        with anyio.CancelScope() as scope:
            scope.cancel()
            try:
                await anyio.sleep(0)
            except anyio.get_cancelled_exc_class() as ex:
                cancellation.append(ex)
                raise
        control.start("member")
        async for _ in control.events():
            pass
        return "all_done"

    agent_ = (
        _react(_Recording([_submit("42")]))
        if persistent
        else generator(scripted_model(), answer="42")
    )
    ran = _Ran(
        await _eval(
            swarm(
                member(agent_, name="member", persistent=persistent),
                controller=_controller(run_controller, f"limits_test_{uuid4().hex}"),
                channels=[],
                result=answer_result(answer_key=key),
            ),
            message_limit=8,
        )
    )
    ledger = _turn_seam_ledger(ran)
    if raised == "mixed":
        # the key's own error, with its context, fails the sample as before; the
        # ledger still names the held limit
        assert ran.sample.error is not None
        traceback = ran.sample.error.traceback
        assert "ValueError: no key" in traceback and "underlying" in traceback
        assert ("AnswerKeyError" in traceback) == persistent
        assert "ExceptionGroup" not in traceback
        assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
            "sample_limit",
            "sample_limit:message",
            True,
        )
        return
    assert ran.sample.error is None, ran.sample.error.traceback
    assert ran.sample.limit is not None and ran.sample.limit.type == "message"
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "sample_limit",
        "sample_limit:message",
        False,
    )
    assert [m.status for m in ledger.members] == [
        "cancelled" if persistent and raised == "cancelled" else "submitted"
    ]
    # the final step ran: with no key, vote found nothing and first chose the answer
    assert (ran.record.final.chain, ran.record.final.mode) == (
        ["vote", "first"],
        "first",
    )


@pytest.mark.anyio
async def test_the_first_held_limit_is_raised_over_a_later_one() -> None:
    # a call in the member's background work reaches the sample's turn limit and the
    # member's together, in one error; the member then answers, and the final step
    # meets the sample's message limit, which is held too, but the first error is the
    # one raised, as it was raised
    model = scripted_model()
    first: list[LimitExceededError] = []

    @agent
    def records_its_limit() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            state.output = await model.generate(state.messages)
            done = anyio.Event()

            async def call() -> None:
                try:
                    await model.generate("x")
                except LimitExceededError as ex:
                    first.append(ex)
                    raise
                finally:
                    done.set()

            background(call)
            await done.wait()
            return state

        return execute

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("member")
        async for _ in control.events():
            pass
        return "all_done"

    async with sample(turns=1, messages=1):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(
                    records_its_limit(),
                    name="member",
                    # its own message limit replaces the sample's for its conversation
                    limits=[turn_limit(1), message_limit(10)],
                ),
                controller=_controller(run_controller, f"limits_test_{uuid4().hex}"),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
        record = _transcript_result(store())
    [held] = first
    assert raised.value is held
    assert [limit.type for limit in held.limits] == ["turn", "turn"]
    assert held.limits[0].source is roots.turn
    assert getattr(held, "__notes__", None) is None
    assert (ledger.ended_by, ledger.interrupted) == ("sample_limit:turn", False)
    # the final step met the message limit, which left the answer provisional
    assert record is not None and record.final.provisional


# A model call refused by the sample's turn limit, raised in a group with an error of
# the provider's, as overlapping calls raise them. The provider's error was raised from
# `underlying` (`chain` "cause") or while handling it ("context").
async def _refused_with_a_foreign_error(
    model: Model, chain: str, underlying: ConnectionError
) -> None:
    try:
        try:
            raise underlying
        except ConnectionError as ex:
            if chain == "cause":
                raise RuntimeError("the provider failed") from ex
            raise RuntimeError("the provider failed")  # noqa: B904
    except RuntimeError as ex:
        foreign = ex
    try:
        await model.generate("x")
    except LimitExceededError as ex:
        raise ExceptionGroup("calls", [ex, foreign]) from None
    raise AssertionError("the call was not refused")


@pytest.mark.anyio
@pytest.mark.parametrize("chain", ["cause", "context"])
@pytest.mark.parametrize(
    "where", ["background", "controller", "verifier", "final_verifier"]
)
async def test_a_group_holding_a_sample_limit_raises_its_other_errors(
    where: str, chain: str
) -> None:
    # the member's call reaches the sample's turn limit of 1; the site's next call is
    # refused, in a group with a foreign error: the limit is held, and the foreign
    # error alone is raised, with its own cause or context
    model = scripted_model()
    calls: list[str] = []
    underlying = ConnectionError("the connection was reset")

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        calls.append(answer)
        # the final step's call is the second, after the run checked the submission
        if where == "verifier" or len(calls) > 1:
            await _refused_with_a_foreign_error(model, chain, underlying)
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("member")
        async for _ in control.events():
            pass
        if where == "controller":
            await _refused_with_a_foreign_error(model, chain, underlying)
        return "all_done"

    @agent
    def in_background() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            state.output = await model.generate(state.messages)
            done = anyio.Event()

            async def call() -> None:
                try:
                    await _refused_with_a_foreign_error(model, chain, underlying)
                finally:
                    done.set()

            background(call)
            await done.wait()
            return state

        return execute

    agent_swarm = swarm(
        member(
            in_background() if where == "background" else generator(model, answer="42"),
            name="member",
        ),
        controller=_controller(run_controller, f"limits_test_group_{uuid4().hex}"),
        channels=[],
        result=(
            artifact_result(verifier=verifier)
            if where == "final_verifier"
            else answer_result(verifier=verifier if where == "verifier" else None)
        ),
    )
    async with sample(turns=1):
        with pytest.raises(BaseException) as raised:
            await agent_swarm(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
    [error] = _leaves(raised.value)
    assert isinstance(error, RuntimeError) and str(error) == "the provider failed"
    # with the chain it had
    if chain == "cause":
        assert error.__cause__ is underlying
    else:
        assert error.__cause__ is None and not error.__suppress_context__
        assert error.__context__ is underlying
    assert (ledger.ended_by, ledger.interrupted) == ("sample_limit:turn", True)


@pytest.mark.anyio
@pytest.mark.parametrize("children", [1, 2])
async def test_a_cancellation_grouped_with_a_held_limit_ends_the_final_step(
    children: int,
) -> None:
    # the final step's verifier is cancelled from outside while its own task group
    # runs: its body raises the limit its refused call met, and its `children` child
    # tasks the cancellation, which a backend may group with it; with the limit held,
    # what is left can still be a group of cancellations
    model = scripted_model()
    calls: list[str] = []
    waiting = anyio.Event()

    async def verifier(answer: str, metadata: dict[str, Any]) -> Verdict:
        calls.append(answer)
        if len(calls) == 1:
            return Verdict(passed=True)
        try:
            await model.generate("check")
        except LimitExceededError as ex:
            refused = ex
        else:
            raise AssertionError("the call was not refused")
        async with anyio.create_task_group() as tg:
            for _ in range(children):
                tg.start_soon(anyio.sleep_forever)
            waiting.set()
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                raise refused from None
        return Verdict(passed=True)

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("member")
        async for _ in control.events():
            pass
        return "all_done"

    agent_swarm = swarm(
        member(generator(model, answer="42"), name="member"),
        controller=_controller(run_controller, f"limits_test_group_{uuid4().hex}"),
        channels=[],
        result=artifact_result(verifier=verifier),
    )
    async with sample(turns=1):
        # cancelled from outside once the verifier waits in its task group
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:

                async def cancel_once_waiting() -> None:
                    await waiting.wait()
                    scope.cancel()

                tg.start_soon(cancel_once_waiting)
                await agent_swarm(
                    AgentState(messages=[ChatMessageUser(content="task")])
                )
        ledger = _ledger()
    assert scope.cancelled_caught and len(calls) == 2
    assert (ledger.ended_by, ledger.interrupted, ledger.final_cancelled) == (
        "sample_limit:turn",
        True,
        True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "budget,stop_reason",
    [
        # the cost meter's watch is checked before the cost cap
        pytest.param(Budget(cost=0.5, derive=False), "sample_limit", id="cost-cap"),
        # Inspect checks every token node before any cost node, so the cap stops first
        pytest.param(
            Budget(tokens=TOKENS_PER_CALL // 2, derive=False),
            "swarm_cap",
            id="token-cap",
        ),
    ],
)
async def test_the_watch_holds_a_sample_limit_reached_with_an_explicit_cap(
    budget: Budget, stop_reason: str
) -> None:
    # one $1 call reaches the explicit cap and the sample's $0.75 cost limit; the
    # member catches the error and returns, and its peer waits
    async with sample(cost=0.75):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                [
                    member(
                        _catches_its_limit(scripted_model(cost=1.0)), name="spender"
                    ),
                    member(_idles(scripted_model(cost=1.0), 0.05), name="waiter"),
                ],
                channels=[],
                budget=budget,
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
    # the sample's limit alone, as the watch built it
    assert raised.value.source is roots.cost and raised.value.limits == [raised.value]
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        stop_reason,
        "sample_limit:cost",
        False,
    )
    # the waiter had its grace
    assert {m.name: m.status for m in ledger.members} == {
        "spender": "submitted",
        "waiter": "submitted",
    }


@agent
def _idles(model: Model, seconds: float) -> Agent:
    # waits, as a member in a long tool call does, with a priced model for the swarm's
    # cost check
    async def execute(state: AgentState) -> AgentState:
        await anyio.sleep(seconds)
        state.output = ModelOutput.from_content(str(model), "done")
        return state

    return execute


@agent
def _catches_its_limit(model: Model, calls: int = 1) -> Agent:
    # `calls` calls, whose limit errors the agent drops, as a tool consumes them
    async def execute(state: AgentState) -> AgentState:
        for _ in range(calls):
            try:
                state.output = await model.generate(state.messages)
            except LimitExceededError:
                pass
        return state

    return execute


@pytest.mark.anyio
@pytest.mark.parametrize("prior", [0, 1], ids=["fresh", "prior-spend"])
@pytest.mark.parametrize("kind", ["token", "cost"])
async def test_the_watch_holds_a_sample_limit_reached_exactly(
    kind: str, prior: int
) -> None:
    # `prior` calls before the swarm, then the member's first call, spend exactly the
    # sample's limit, which allows it; the second is refused for reaching it, and the
    # member drops that error. Inspect's exit check records only an exceeded limit, so
    # only the watch holds this one, from the sample's usage, not the swarm's.
    model = scripted_model(cost=1.0)
    async with sample(
        tokens=TOKENS_PER_CALL * (prior + 1) if kind == "token" else None,
        cost=1.0 * (prior + 1) if kind == "cost" else None,
    ):
        for _ in range(prior):
            await model.generate("before the swarm")
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(_catches_its_limit(model, calls=2), name="spender"),
                channels=[],
                budget=Budget(derive=False),
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
    root = roots.token if kind == "token" else roots.cost
    assert raised.value.source is root
    assert raised.value.value == raised.value.limit == root.limit
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "sample_limit",
        f"sample_limit:{kind}",
        False,
    )
    assert [m.status for m in ledger.members] == ["submitted"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["token", "cost"])
async def test_the_watch_allows_a_call_that_spends_exactly_the_limit(kind: str) -> None:
    # the member's one call spends exactly the sample's limit, which allows it, and it
    # makes no other: nothing is held, and the swarm ends as it would have
    async with sample(
        tokens=TOKENS_PER_CALL if kind == "token" else None,
        cost=1.0 if kind == "cost" else None,
    ):
        await swarm(
            member(_catches_its_limit(scripted_model(cost=1.0)), name="spender"),
            channels=[],
            budget=Budget(derive=False),
        )(AgentState(messages=[ChatMessageUser(content="task")]))
        ledger = _ledger()
        record = _transcript_result(store())
    assert (ledger.ended_by, ledger.interrupted) == (None, False)
    assert ledger.stop_reason != "sample_limit"
    assert [m.status for m in ledger.members] == ["submitted"]
    assert record is not None and not record.final.provisional


@pytest.mark.anyio
async def test_a_held_limit_is_raised_with_a_write_failure_as_its_note() -> None:
    # the controller names a reason the record cannot hold, then its model call is
    # refused by the sample's turn limit of 0
    model = scripted_model()

    async def run_controller(control: SwarmControl) -> StopReason:
        control.start("a")
        async for _ in control.events():
            pass
        control.choose_answer("a", reason="tc://artifact")
        await model.generate("decide")
        return "chosen"

    async with sample(turns=0):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(generator(model, calls=0, answer="42"), name="a"),
                controller=_controller(run_controller, f"limits_test_{uuid4().hex}"),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
    assert raised.value.source is roots.turn
    assert any("cannot be written" in note for note in raised.value.__notes__)
    # the swarm stopped in order on the held limit
    assert (ledger.stop_reason, ledger.interrupted) == ("sample_limit", False)


# ---------------------------------------------------------------------------
# Derived cost and token caps without a reserve


@pytest.mark.anyio
async def test_a_derived_cap_does_not_stop_the_swarm_before_the_sample_limit() -> None:
    # $0.15 spent before the swarm under a $1.15 sample cost limit derives a cap of
    # just under $1, which a $1 call is over by rounding while the sample's node is
    # exactly at its limit. The cap tests nothing, so it does not stop the swarm
    # there: the member's next call is refused for reaching the sample's limit, which
    # the swarm holds and raises
    async with sample(cost=1.15):
        await scripted_model(cost=0.15).generate("before the swarm")
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(generator(scripted_model(cost=1.0), calls=2), name="spender"),
                channels=[],
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
    # the rounding this case rests on
    cap = ledger.caps["cost"]
    assert cap is not None and cap < 1.0 and roots.cost.usage == roots.cost.limit
    assert raised.value.source is roots.cost
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "sample_limit",
        "sample_limit:cost",
        False,
    )
    assert [m.status for m in ledger.members] == ["sample_limit:cost"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["token", "cost"])
async def test_a_swarm_started_after_the_sample_limit_is_reached_raises_it(
    kind: str,
) -> None:
    # a call before the swarm spends exactly the sample's limit, which allows it. The
    # swarm would derive a cap of zero, so its start raises the sample's own limit
    # error, as the member's first call would be refused, before any member runs and
    # without writing a record or a ledger
    model = scripted_model(cost=1.0)
    async with sample(
        tokens=TOKENS_PER_CALL if kind == "token" else None,
        cost=1.0 if kind == "cost" else None,
    ) as t:
        await model.generate("before the swarm")
        with pytest.raises(LimitExceededError) as raised:
            await swarm(member(generator(model), name="a"), channels=[])(
                AgentState(messages=[ChatMessageUser(content="task")])
            )
        roots = sample_limits()
        assert store().get(LEDGER_KEY) is None
        assert _transcript_result(store()) is None
    assert raised.value.source is (roots.token if kind == "token" else roots.cost)
    assert raised.value.limits == [raised.value]
    assert [e.model for e in t.events if isinstance(e, ModelEvent)] == [str(model)]


@agent
def _spends_then_nests(model: Model, inner: Agent) -> Agent:
    # spends exactly the sample's limit, then runs a swarm of its own
    async def execute(state: AgentState) -> AgentState:
        state.output = await model.generate(state.messages)
        return await inner(state)

    return execute


@pytest.mark.anyio
async def test_a_nested_swarm_started_after_the_sample_limit_is_reached_is_held() -> (
    None
):
    # the outer member's call spends exactly the sample's $1 cost limit; the swarm it
    # then starts raises the sample's limit at start, which the outer member holds:
    # the outer swarm stops in order and raises it
    model = scripted_model(cost=1.0)
    inner = swarm(member(generator(model), name="inner"), channels=[])
    async with sample(cost=1.0):
        with pytest.raises(LimitExceededError) as raised:
            await swarm(
                member(_spends_then_nests(model, inner), name="outer"), channels=[]
            )(AgentState(messages=[ChatMessageUser(content="task")]))
        roots = sample_limits()
        ledger = _ledger()
    assert raised.value.source is roots.cost
    assert (ledger.stop_reason, ledger.ended_by, ledger.interrupted) == (
        "sample_limit",
        "sample_limit:cost",
        False,
    )
    assert [m.status for m in ledger.members] == ["sample_limit:cost"]
    assert ledger.calls.calls == 1


@solver
def _spends(model: Model) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await model.generate("solve")
        return state

    return solve


_SPENT = {"cost_limit": 1.0, "token_limit": TOKENS_PER_CALL}
_NO_CAPS: dict[str, float | None] = {"cost": None, "tokens": None, "time": None}


def _mixed(input: list[ChatMessage]) -> ModelOutput:
    # 30 input and 20 output tokens, so $0.40 at the scripted price of $1 per 50 output
    # tokens
    result = ModelOutput.from_content("mockllm", "ok")
    result.usage = ModelUsage(input_tokens=30, output_tokens=20, total_tokens=50)
    return result


@pytest.mark.parametrize(
    "limits, budget, calls, caps, stop_reason, sample_limit",
    [
        # the solver spends exactly the sample's cost and token limits
        (_SPENT, Budget(), 5, _NO_CAPS, "submitted", None),
        # the solver leaves $2.50 and 100 tokens, less than the judge's five calls use
        (
            {"cost_limit": 3.5, "token_limit": 3 * TOKENS_PER_CALL},
            Budget(),
            5,
            _NO_CAPS,
            "submitted",
            None,
        ),
        # the solver's call goes over the sample's cost limit, which ends the solve
        ({"cost_limit": 0.5}, Budget(), 5, _NO_CAPS, "submitted", "cost"),
        (
            _SPENT,
            Budget(cost=1.0),
            3,
            {**_NO_CAPS, "cost": 1.0},
            "swarm_cap",
            None,
        ),
        # an output-only cap meters 20 tokens a call, not 50
        (
            _SPENT,
            Budget(tokens="output:50"),
            3,
            {**_NO_CAPS, "tokens": 50},
            "swarm_cap",
            None,
        ),
    ],
    ids=["spent", "left", "exceeded", "explicit-cost", "explicit-output-tokens"],
)
def test_a_scorers_swarm_derives_no_caps(
    tmp_path: Path,
    limits: dict[str, Any],
    budget: Budget,
    calls: int,
    caps: dict[str, float | None],
    stop_reason: str,
    sample_limit: str | None,
) -> None:
    # after the solvers no sample limit applies, so a default budget's swarm in the
    # scorer starts and makes all five calls, whatever the solver left of the sample's
    # limits; a cap set in the Budget still stops it, at its third call
    model = scripted_model(cost=1.0)
    script = Script(respond=_mixed)
    judge = swarm(
        member(generator(scripted_model(script, cost=1.0), calls=5), name="judge"),
        channels=[],
        budget=budget,
    )
    ledgers: list[SwarmLedger] = []

    @scorer(metrics=[accuracy()])
    def judged() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            await run(judge, "Judge the answer.")
            ledgers.append(_ledger())
            return Score(value=CORRECT)

        return score

    [log] = eval(
        Task(
            dataset=[Sample(input="task")],
            solver=_spends(model),
            scorer=judged(),
            **limits,
        ),
        model=model,
        log_dir=str(tmp_path),
        display="none",
    )
    assert log.status == "success"
    assert log.samples is not None
    [logged] = log.samples
    assert (logged.limit.type if logged.limit else None) == sample_limit
    [ledger] = ledgers
    assert script.calls == calls
    assert ledger.caps == caps
    assert ledger.stop_reason == stop_reason
