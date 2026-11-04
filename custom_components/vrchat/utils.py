"""Utils for the VRChat integration."""

import asyncio
import base64


async def async_finish_task[T](task: asyncio.Task[T]) -> T:
    """Finish a task before propagating even repeated caller cancellations."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def svg_file_uri(svg: str):
    """Turn svg string into file uri."""
    return f"data:image/svg+xml;charset=utf-8;base64,{base64.b64encode(svg.encode()).decode('ascii')}"
