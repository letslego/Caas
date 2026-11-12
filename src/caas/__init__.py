"""Enterprise Context-as-a-Service reference implementation."""

__version__ = "0.8.0"

from .context_service import ContextService, open_context
from .factory import open_memory
from .multiscope import Conflict, Denied, Memory, Principal
from .sdk import CaasClient, CaasError

__all__ = [
    "CaasClient",
    "CaasError",
    "Conflict",
    "ContextService",
    "Denied",
    "Memory",
    "Principal",
    "RedisMemory",
    "open_context",
    "open_memory",
    "__version__",
]


def __getattr__(name: str):
    if name == "RedisMemory":
        from .redis_memory import RedisMemory

        return RedisMemory
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
