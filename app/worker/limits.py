"""Limits for processes that open untrusted documents."""

import resource
import sys

# More than the largest file any supported document turns into.
_MAX_FILE_BYTES = 2 * 1024**3


def limit_process(memory_bytes: int) -> None:
    """Limit this process and every process it starts; each gets the whole amount for itself.

    A file of a few kilobytes can unpack into gigabytes. Without this, it would take the memory of
    the jobs next to it.
    """
    if sys.platform != "linux":
        return  # development on macOS, which does not support the limit
    resource.setrlimit(resource.RLIMIT_DATA, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (_MAX_FILE_BYTES, _MAX_FILE_BYTES))
