"""The state of the AI change tools, per house: the pending codes, the rate limit, the change log and the lock.

No import of Home Assistant's llm module here: the coordinator imports this module, and a failure in the change tools must
never stop the integration from setting up.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

CODE_SECONDS = 300
RATE_LIMIT = 10  # applied changes in RATE_WINDOW, per house
RATE_WINDOW = timedelta(hours=1)
CHANGES_KEEP = 20


@dataclass
class Pending:
    """A previewed change, waiting for its code. Bound to the values, the house's state and the caller."""

    values: dict[str, Any]
    state: dict[str, Any]
    expires: datetime  # UTC
    caller: dict[str, Any]
    preview: dict[str, Any]


@dataclass
class ChangeState:
    """One house's codes, rate limit, change log and lock (in memory: a reload makes a new one)."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, Pending] = field(default_factory=dict)
    applied: deque[datetime] = field(default_factory=lambda: deque(maxlen=RATE_LIMIT))  # UTC
    changes: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=CHANGES_KEEP))
