"""External storage adapters. Memee is the intelligence layer; adapters plug
Memee knowledge into other managed stores (CMAM, Turso, S3, etc.) without
duplicating the confidence / quality / routing logic.
"""

from memee.adapters.memory_tool import (
    TOOL_DEFINITION,
    MemeeMemoryTool,
    is_error_result,
)

__all__ = ["MemeeMemoryTool", "TOOL_DEFINITION", "is_error_result"]
