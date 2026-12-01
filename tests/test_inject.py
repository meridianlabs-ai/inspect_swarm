from typing import Any

import pytest
from inspect_ai._eval.task.log import plan_to_eval_plan
from inspect_ai._util.registry import create_registry_object
from inspect_ai.agent import Agent, AgentState, agent, as_solver, run
from inspect_ai.agent._channel import agent_channel
from inspect_ai.model import GenerateConfig, ModelOutput
from inspect_ai.solver import Plan
from inspect_ai.tool import ToolDef, ToolError
from inspect_ai.util import Limit, message_limit, token_limit
from inspect_swe import claude_code

from inspect_swarm import (
    member,
    messages,
    shared_memory,
    swarm,
    swarm_bridged_tools,
    swarm_tools,
)
from inspect_swarm._budget import current_member

from .swarm_runtime import generator, scripted_model
from .test_binding import binding_test_loop
from .test_shared_memory_channel import _identifier
from .test_turn_seam import (
    _eval,
    _react,
    _Recording,
    _run,
    _starting,
    _submit,
    two_loops,
)


def test_inject_selection_is_validated_and_logged() -> None:
    for invalid in (None, 0, 1, "all", ("a",), [1], ["a", "a"]):
        with pytest.raises(ValueError, match="inject"):
            messages(inject=invalid)  # type: ignore[arg-type]

    @agent
    def worker() -> Agent:
        raise AssertionError("construction must not build the members")

    for selection in (["a"], ["a-3"], ["A-1"]):
        with pytest.raises(ValueError, match="not a member"):
            swarm(
                member(worker, name="a", count=2), channels=messages(inject=selection)
            )

    selection = ["a-2"]
    channel = messages(inject=selection)
    selection.append("absent")

    def arm(selected: Any) -> Agent:
        return swarm(member(worker, name="a", count=2), channels=[selected])

    [step] = plan_to_eval_plan(Plan([as_solver(arm(channel))]), GenerateConfig()).steps
    assert step.params["channels"][0]["params"] == {"inject": ["a-2"]}
    rebuilt = create_registry_object(
        "swarm_channel", "inspect_swarm/messages", {"inject": ["a-2"]}
    )
    arm(rebuilt)
    assert (
        len({_identifier(arm(c)) for c in (messages(), channel, messages(inject=True))})
        == 3
    )
    # The same channel resolves to each roster at construction, not the previous one.
    with pytest.raises(ValueError, match="not a member"):
        swarm(member(worker, name="b"), channels=channel)


@pytest.mark.parametrize("selection", [True, ["cli-2"]])
@pytest.mark.parametrize("namespace", [True, False])
def test_inject_refuses_selected_bridged_members(
    selection: bool | list[str], namespace: bool
) -> None:
    @agent
    def worker() -> Agent:
        raise AssertionError("construction must not build the members")

    bridge = member(
        claude_code if namespace else worker,
        name="cli",
        count=2,
        bridged=None if namespace else True,
    )
    with pytest.raises(ValueError, match="cli-.*bridged"):
        swarm([member(worker, name="a"), bridge], channels=messages(inject=selection))
    for allowed in (False, [], ["a"]):
        swarm([member(worker, name="a"), bridge], channels=messages(inject=allowed))


@agent
def _owned_reader(inner: Agent, seen: list[set[str]]) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        # A source resolved before the gate cannot bind the reader.
        seen.append({ToolDef(t).name for t in await swarm_tools().tools()})
        return await inner(state)

    return execute


@agent
def _same_channel_child(seen: list[set[str]]) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        seen.append({ToolDef(t).name for t in await swarm_tools().tools()})
        return state

    return execute


@agent
def _probe_reader(seen: list[set[str]]) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_channel() as channel:
            await channel.before_turn(state.messages, state)
            seen.append({ToolDef(t).name for t in await swarm_tools().tools()})
            await run(_same_channel_child(seen), state.messages)
        return state

    return execute


@pytest.mark.anyio
async def test_inject_reserves_the_reader_for_the_gate_channel_and_span() -> None:
    seen: list[set[str]] = []
    await _run(
        [member(_owned_reader(_probe_reader(seen), seen), name="a")],
        _starting({}),
        channels=[messages(inject=True), shared_memory(), binding_test_loop()],
    )
    assert seen[0] == seen[2] == {"shared_memory", "swarm_wait"}
    assert {"read_messages", "send_message", "loop_write", "shared_memory"} <= seen[1]


@agent
def _bridge_probe() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        for tool in swarm_bridged_tools(["messages", "shared_memory"]).tools:
            with pytest.raises(ToolError, match="bridged member"):
                # With no corresponding channel or parameters, the common guard
                # still has to reject the call before looking up its target.
                await tool()
        context = current_member.get()
        assert context is not None and not context.bridge_used
        return state

    return execute


@agent
def _bridges_before_and_after() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        await run(_bridge_probe(), state.messages)
        async with agent_channel() as channel:
            await channel.before_turn(state.messages, state)
            await _bridge_probe()(state)
            await swarm_tools().tools()
            await run(_bridge_probe(), state.messages)
        return state

    return execute


@pytest.mark.anyio
async def test_inject_refuses_bridge_calls_before_and_after_tool_binding() -> None:
    await _run(
        [member(_bridges_before_and_after(), name="a")],
        _starting({}),
        channels=[messages(inject=True)],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["return", "error", "limit", "setup"])
async def test_inject_requires_the_gate_even_for_member_produced_endings(
    ending: str,
) -> None:
    @agent
    def error() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            raise ValueError("own error")

        return execute

    built = (
        error()
        if ending == "error"
        else _react(_Recording([_submit()]))
        if ending == "setup"
        else generator(scripted_model(), calls=0)
    )
    limits: list[Limit] = [message_limit(2)] if ending == "setup" else []
    if ending == "limit":
        built = generator(scripted_model(), calls=None)
        limits = [token_limit(1)]
    sample = await _eval(
        swarm(member(built, name="a", limits=limits), channels=messages(inject=True))
    )
    assert sample.error is not None
    assert "never reached a turn boundary" in sample.error.message
    if ending == "error":
        assert "own error" in sample.error.traceback


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["submitted", "unsubmitted", "persistent"])
async def test_inject_requires_own_loop_wiring_for_normal_returns(ending: str) -> None:
    @agent
    def cutoff() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_channel() as channel:
                await channel.before_turn(state.messages, state)
                state.output = ModelOutput.from_content(
                    "mockllm", "cutoff", stop_reason="model_length"
                )
            return state

        return execute

    built = cutoff() if ending == "unsubmitted" else _react(_Recording([_submit()]))
    sample = await _eval(
        swarm(
            member(built, name="a", persistent=ending == "persistent"),
            channels=messages(inject=True),
        )
    )
    assert sample.error is not None
    assert "must use swarm_tools() in its own loop" in sample.error.message


@pytest.mark.anyio
async def test_inject_refuses_a_second_top_level_loop() -> None:
    first = _react(_Recording([_submit()]), tools=[swarm_tools()])
    second = _react(_Recording([_submit()]), tools=[swarm_tools()])
    sample = await _eval(
        swarm(
            member(two_loops(first, second, "awaited"), name="a"),
            channels=messages(inject=True),
        )
    )
    assert sample.error is not None
    assert "second agent loop" in sample.error.message
