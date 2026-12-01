"""Connect durable index projections to event intake and service startup."""
import logging
import os
from pathlib import Path

from core.views.index_events import capture, flush


def record_event(backend, event):
    capture(backend, event)


def after_commit(backend):
    try:
        flush(backend.store)
    except (OSError, ValueError):
        # The accepted event and its pending projection can be retried together
        # on the next receipt or service startup.
        logging.getLogger(__name__).warning('Index exports are pending; file update did not finish')


def startup(backend):
    # Service configuration is independent of the test socket. The default
    # keeps generated files with the ledger that owns them.
    configured = os.environ.get('ANPAI_VIEWS_EXPORTS')
    root = Path(configured) if configured else backend.data_dir.resolve() / 'exports'
    if not root.is_absolute() or root.is_symlink():
        raise ValueError('ANPAI_VIEWS_EXPORTS must name an absolute directory without symlinks')
    if configured:
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError('ANPAI_VIEWS_EXPORTS must name an existing directory without symlinks')
    else:
        root.mkdir(mode=0o700, exist_ok=True)
    backend.views_exports = root
    after_commit(backend)
