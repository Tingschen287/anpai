"""M3 shadow intake. See README.md for service and test integration."""
from .content import ContentFiles
from .intake import Intake, external_summary, match_route

__all__ = ['ContentFiles', 'Intake', 'external_summary', 'match_route']
