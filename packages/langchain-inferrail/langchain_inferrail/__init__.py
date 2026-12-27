"""LangChain loader and tools for Inferrail: web pages as markdown, package vulnerability checks
and domain lookups, paid per delivered result from one prepaid API key."""

from .client import InferrailClient, InferrailError
from .loader import InferrailLoader
from .tools import (
    InferrailDomainLookup,
    InferrailPackageCheck,
    InferrailWebRead,
    inferrail_tools,
)

__all__ = [
    "InferrailClient",
    "InferrailDomainLookup",
    "InferrailError",
    "InferrailLoader",
    "InferrailPackageCheck",
    "InferrailWebRead",
    "inferrail_tools",
]
__version__ = "0.1.0"
