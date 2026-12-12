"""Shared pipe and socket waits for supervisors and provider workers."""

import errno
import math
import select


def wait_readable(fd: int, timeout: float) -> bool:
    """Wait for data or EOF, including descriptors above select's FD_SETSIZE."""
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    events = poller.poll(math.ceil(timeout * 1000))
    if not events:
        return False
    if events[0][1] & select.POLLNVAL:
        raise OSError(errno.EBADF, "invalid pipe or socket descriptor")
    # A hangup can have unread data. Let the caller read it before observing EOF.
    return True
