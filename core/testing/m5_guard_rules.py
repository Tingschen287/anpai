"""Read the active service guard names without changing guard rules or suggestions."""
from core.gate import guards


def install(control):
    control.observers['guard_rules'] = lambda _root: sorted(guards._FIELDS)
