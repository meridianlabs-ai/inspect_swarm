from inspect_ai.agent import AgentChannel
from inspect_ai.agent._channel import current_agent_channel
from inspect_ai.log._samples import sample_active
from inspect_ai.tool import Tool, ToolSource
from inspect_ai.util._span import current_agent_span_id

from ._bus import SwarmBus, current_bus


# Holds no state, so one object serves every member, sample and run: the member, its
# binding and the run's bus are read from ContextVars at each resolution.
class _SwarmTools(ToolSource):
    async def tools(self) -> list[Tool]:
        bus = current_bus.get()
        context = bus.member() if bus is not None else None
        if bus is None or context is None:
            return []
        loop = current_agent_channel()
        # no await from here to the binding, so two loops resolving at once cannot both
        # bind; the member's own loop resolves its tools before it can start a subagent
        if context.bridge_used:
            raise RuntimeError(
                f"swarm_tools() was resolved in {context.name}, which has used swarm_bridged_tools(). A member uses one or the other: a bridged member's CLI is its own loop, and a second one would read its inbox too."
            )
        if context.inject:
            own = not bus.nested(context)
            tools = loop_tools(bus, own)
            if own:
                context.tools_wired = True
            return tools
        if context.loop is None:
            context.loop = loop
            context.loop_span = current_agent_span_id()
            context.acp_bound = acp_bound(loop)
            context.tools_wired = True
        return loop_tools(bus, context.loop is loop)


# The tools of a loop of a member: the member's own loop gets every channel's, its other
# loops those of "member"-reach channels; and swarm_wait, when a channel the loop reaches
# wakes waits.
def loop_tools(bus: SwarmBus, own: bool) -> list[Tool]:
    tools = [
        tool
        for name, state in bus.states.items()
        if own or bus.reach[name] == "member"
        for tool in state.tools()
    ]
    wait = bus.waits.tool(own)
    if wait is not None:
        tools.append(wait)
    return tools


def swarm_tools() -> ToolSource:
    """The tools of the swarm's channels, for a member's agent.

    Pass it in the member's tools, `react(tools=[bash(), swarm_tools()])`. The member's own loop gets the tools of every channel of the swarm that has them; its nested loops, such as a `deepagent()` member's subagents, get only those of channels whose `reach` is `"member"`. A loop also gets `swarm_wait`, which waits for other members' work, when one of the channels it reaches wakes waits, as `shared_memory()` does. With automatic message injection, the turn gate identifies the member's own loop before its tools resolve, and that channel and agent span must resolve `swarm_tools()` successfully. Sources resolved before that gate, or outside its channel and span, get only member-reach tools. Otherwise the member's own loop is the first in which the tools are resolved, which for `react()` and `deepagent()` members is their top-level loop. Each tool acts as the member, whichever loop calls it.

    The same member definition serves swarms with different channels, and one with none. Outside a swarm it gives no tools.

    Returns:
        A tool source.
    """
    return _SwarmTools()


def acp_bound(loop: AgentChannel) -> bool:
    # whether the sample's ACP session drives this loop, so that an operator's
    # messages in the log can be attributed to the member
    active = sample_active()
    transport = active.acp_transport if active is not None else None
    ref = transport.ref if transport is not None else None
    return ref is not None and ref._channel is loop  # pyright: ignore[reportPrivateUsage]
