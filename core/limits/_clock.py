"""Private clock safeguards shared by quota and bot-pair limits."""
from datetime import timedelta
from threading import Lock
from time import monotonic


# One local day plus the largest ordinary daylight-saving change.
MAX_CLOCK_SKEW = timedelta(hours=25)
_WARNING_INTERVAL = 10 * 60
_warnings = {}
_lock = Lock()


def warn(logger, identity, message, *args, ignored_future=False):
    """Emit once per key and interval, reporting suppressed repeats next time."""
    tick = monotonic()
    with _lock:
        previous, suppressed = _warnings.get(identity, (None, 0))
        if previous is not None and tick - previous < _WARNING_INTERVAL:
            _warnings[identity] = (previous, suppressed + 1)
            return
        _warnings[identity] = (tick, 0)
        logger.warning(message + ' (ignored_future=%s, suppressed=%d)',
                       *args, ignored_future, suppressed)
