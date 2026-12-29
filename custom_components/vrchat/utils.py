"""Utils for the VRChat integration."""

import asyncio
import base64
import re

from homeassistant.core import HomeAssistant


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


def get_totp_code(hass: HomeAssistant, entity_id: str | None) -> str | None:
    """Return a usable six-digit code without converting away leading zeroes."""
    if entity_id is None or (entity := hass.states.get(entity_id)) is None:
        return None
    code = entity.state
    return code if isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) else None
