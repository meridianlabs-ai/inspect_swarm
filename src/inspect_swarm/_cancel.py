import asyncio
import math

import anyio
import anyio.lowlevel


# Whether the current task is cancelled: by its own scope or an enclosing one, or, on
# asyncio, by the task's own `cancel()` (as `asyncio.timeout()` and `wait_for()` do),
# which no AnyIO scope knows of and which stays requested after a callee caught it.
def cancelled() -> bool:
    if anyio.current_effective_deadline() == -math.inf:
        return True
    try:
        task = asyncio.current_task()
    except RuntimeError:
        # not on asyncio
        return False
    return task is not None and task.cancelling() > 0


# Raises the current task's cancellation, when `cancelled()`, after a callee that
# caught it returned.
async def end_if_cancelled() -> None:
    await anyio.lowlevel.checkpoint_if_cancelled()
    if cancelled():
        # asyncio's own cancellation, which the checkpoint does not deliver
        raise asyncio.CancelledError()
