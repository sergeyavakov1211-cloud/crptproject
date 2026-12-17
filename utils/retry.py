import asyncio
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")


async def run_with_retry(
    *,
    retries: int,
    delay_sec: float,
    on_error: Callable[[int, Exception], None],
    func: Callable[[], Awaitable[T]],
) -> T:
    attempts = retries + 1
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await func()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            on_error(attempt, exc)
            if attempt < attempts:
                await asyncio.sleep(delay_sec)
    if last_exc is None:
        raise RuntimeError("Retry loop ended without result.")
    raise last_exc
