import asyncio
import random
from typing import Sequence, TypeVar

T = TypeVar("T")


def shuffle_wallets(wallets: Sequence[T], enabled: bool) -> list[T]:
    items = list(wallets)
    if enabled:
        random.shuffle(items)
    return items


async def sleep_range(min_sec: float, max_sec: float) -> float:
    delay = random.uniform(min_sec, max_sec)
    await asyncio.sleep(delay)
    return delay

