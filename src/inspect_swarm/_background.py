from collections.abc import Callable, Coroutine, Sequence
from contextvars import Token
from types import TracebackType
from typing import Any, TypeVarTuple, Unpack, cast

import anyio
from anyio.abc import TaskGroup
from inspect_ai._util._async import unwrap_exception_group
from inspect_ai.util import Limit, LimitExceededError, sample_limits
from inspect_ai.util._background import BackgroundTarget, background_target
from inspect_ai.util._limit import entered_inside

from ._budget import MemberContext, SwarmNode, SwarmTimeNode

PosArgsT = TypeVarTuple("PosArgsT")


# an error an agent raised to stop itself: a sourceless custom limit, every one of them
# when the error combines several; here so that the member wrapper and the owner share it
def self_stop(error: BaseException) -> bool:
    return isinstance(error, LimitExceededError) and all(
        _stops_itself(limit) for limit in error.limits
    )


def _stops_itself(limit: LimitExceededError) -> bool:
    return limit.type == "custom" and limit.source is None


# Whether a limit error is wholly its owner's: its first limit, the one its `source`
# reports, is one of `nodes`, and so is each of its other limits, or is a nested swarm's
# node (a swarm node entered inside the owner, the scope with `marker`), or, with
# `stops`, is a member's stop of itself. A combined error that also holds any other
# limit, such as one agent code entered itself, must reach that limit's owner.
def owns(
    error: BaseException,
    nodes: Sequence[Limit],
    marker: object | None,
    stops: bool = False,
) -> bool:
    def own(limit: Limit | None) -> bool:
        return any(limit is node for node in nodes)

    return (
        isinstance(error, LimitExceededError)
        and own(error.source)
        and all(
            own(limit.source)
            or (
                marker is not None
                and isinstance(limit.source, SwarmNode | SwarmTimeNode)
                and entered_inside(limit.source, marker)
            )
            or (stops and _stops_itself(limit))
            for limit in error.limits
        )
    )


# Whether a limit error holds one of the sample's own token, cost, turn or message
# limits, by the identity of its node, whatever else it holds. The runtime holds such an
# error: no owner outside the swarm could take it.
def holds_sample_limit(error: BaseException) -> bool:
    if not isinstance(error, LimitExceededError):
        return False
    limits = sample_limits()
    roots = (limits.token, limits.cost, limits.turn, limits.message)
    return any(any(limit.source is root for root in roots) for limit in error.limits)


# Takes the leaves that hold a sample limit out of an error, giving each to `hold`:
# returns the first of them, and what is left (None when nothing is), a group still a
# group.
def take_held(
    error: BaseException, hold: Callable[[LimitExceededError], None]
) -> tuple[LimitExceededError | None, BaseException | None]:
    if not isinstance(error, BaseExceptionGroup):
        if not holds_sample_limit(error):
            return None, error
        assert isinstance(error, LimitExceededError)
        hold(error)
        return error, None
    held, rest = cast(BaseExceptionGroup[BaseException], error).split(
        holds_sample_limit
    )
    found = leaves(held) if held is not None else []
    for leaf in found:
        assert isinstance(leaf, LimitExceededError)
        hold(leaf)
    return cast(LimitExceededError, found[0]) if found else None, rest


# An error's leaves: a group's at any depth, in order; any other error alone.
def leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        group = cast(BaseExceptionGroup[BaseException], error)
        return [leaf for e in group.exceptions for leaf in leaves(e)]
    return [error]


# A cancellation, bare or grouped with nothing else.
def cancellation(error: BaseException) -> bool:
    cancelled = anyio.get_cancelled_exc_class()
    if isinstance(error, BaseExceptionGroup):
        group = cast(BaseExceptionGroup[BaseException], error)
        return group.split(cancelled)[1] is None
    return isinstance(error, cancelled)


# The owner of one member's background work: the target of inspect_ai's
# background_target while the member runs, entered once. Leaving it cancels the tasks
# still running and waits for them. A task that raises a limit error holding a sample
# limit, which the runtime holds (the member's `hold`), a limit error that is wholly the
# member's (`owns()`, over `contain`: the member's nodes and the swarm's caps, with any
# stop of itself combined in it), or a sourceless custom limit error, which the task
# raised to stop itself, ends alone; a group loses such leaves first. Any other error
# from a task, or what is left of a group, cancels the block and the other tasks and is
# raised from it, as from the sample's task group.
class MemberBackground:
    def __init__(
        self,
        member: MemberContext,
        contain: Sequence[Limit],
        marker: object | None = None,
    ) -> None:
        # deferred: the bus imports the runtime, which imports this module
        from ._bus._bus import current_bus

        self._member = member
        # the bus of the member's run, which work the member starts may not inherit, as
        # when a nested swarm's controller starts it
        self._bus = current_bus.get()
        self._contain = list(contain)
        # the member's limit scope, which the limits entered inside it record; None
        # counts none of them as the member's
        self._marker = marker
        # tasks background() has started in this owner
        self.started = 0
        # of those, not finished
        self.running = 0
        # of those, ended by a cancellation from the owner or an enclosing scope
        self.cancelled = 0
        self._tg: TaskGroup | None = None
        self._token: Token[BackgroundTarget | None] | None = None
        self._ended = False
        self._changed: anyio.Event | None = None

    async def __aenter__(self) -> "MemberBackground":
        self._changed = anyio.Event()
        self._tg = anyio.create_task_group()
        await self._tg.__aenter__()
        self._token = background_target.set(self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._tg is not None and self._token is not None
        background_target.reset(self._token)
        self._tg.cancel_scope.cancel()
        try:
            # a task group wraps whatever ends it: one exception is raised bare
            with unwrap_exception_group():
                await self._tg.__aexit__(exc_type, exc, tb)
        finally:
            self._ended = True
        # the group's own cancel would absorb a cancellation from outside (the hard
        # stop) that reached the block; keep it
        if isinstance(exc, anyio.get_cancelled_exc_class()):
            raise exc

    def start_soon(
        self,
        func: Callable[[Unpack[PosArgsT]], Coroutine[Any, Any, Any]],
        *args: Unpack[PosArgsT],
    ) -> None:
        if self._ended or self._tg is None:
            # a context saved inside the member and used after it ended
            raise RuntimeError(
                "background(): the member's background work has ended, so no new background work can start."
            )
        # tells the operator, whose pause is withdrawn; a member the operator's pause
        # holds is released and may start it
        admitted = self._member.background_starting()
        if self._member.held and not admitted:
            # a held member does nothing, so its callbacks start no work for it
            raise RuntimeError(
                f"background(): member {self._member.name!r} is held at a turn boundary, so no background work can start for it."
            )
        # the operator's pause guard refuses the member from now on
        self._member.background = True
        self._tg.start_soon(self._run, func, args)
        self.started += 1
        self.running += 1
        self._member.background_running += 1
        if self._member.background_running == 1 and self._bus is not None:
            # the member is no longer waiting, as when another of its tasks starts
            # work while its own loop waits
            self._bus.recheck()

    # returns once no task is running, including tasks started while waiting
    async def wait(self) -> None:
        while self.running:
            assert self._changed is not None
            await self._changed.wait()

    async def _run(
        self,
        func: Callable[..., Coroutine[Any, Any, Any]],
        args: tuple[Any, ...],
    ) -> None:
        # what is left of grouped errors once the member's own leaves end here
        remainder: BaseException | None = None
        try:
            await func(*args)
        except anyio.get_cancelled_exc_class():
            # counted as it leaves the task, so each task is counted once, whichever
            # scope cancelled it
            self.cancelled += 1
            raise
        except LimitExceededError as ex:
            if holds_sample_limit(ex):
                # the runtime holds it and stops the swarm; the task ends alone
                self._member.hold(ex)
            elif not (
                self_stop(ex) or owns(ex, self._contain, self._marker, stops=True)
            ):
                self._member.fatal()
                raise
        except BaseException as ex:
            if not isinstance(ex, BaseExceptionGroup):
                if not cancellation(ex):
                    self._member.fatal()
                raise
            # grouped errors, with a cancellation on trio: the sample limits are held,
            # the member's own leaves end here, as a bare one does, and the rest is
            # raised
            _, rest = take_held(
                cast(BaseExceptionGroup[BaseException], ex), self._member.hold
            )
            if rest is None:
                return
            _, rest = cast(BaseExceptionGroup[BaseException], rest).split(
                lambda e: (
                    self_stop(e) or owns(e, self._contain, self._marker, stops=True)
                )
            )
            if rest is None:
                return
            if cancellation(rest):
                # a cancellation left alone, counted as a bare one is
                self.cancelled += 1
            else:
                # it ends the member and the swarm; the runtime learns of it before the
                # owner cancels and waits for the other tasks
                self._member.fatal()
            remainder = rest
        finally:
            self.running -= 1
            self._member.background_running -= 1
            assert self._changed is not None
            self._changed.set()
            self._changed = anyio.Event()
            if self._member.background_running == 0 and self._bus is not None:
                # the member may now be waiting, and so may every member
                self._bus.recheck()
        if remainder is not None:
            raise remainder
