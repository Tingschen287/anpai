"""Test-only provenance for core modules, bundled plugins and the Graph controller."""
from pathlib import Path

from core.backend import _m3_runtime


def _file(value):
    path = Path(value).resolve(strict=True)
    if not path.is_file():
        raise ValueError('loaded source is not a regular file')
    return path


def _plugin_source(resources, kind, connection):
    source = _file(resources / 'plugins' / kind / 'plugin.py')
    if kind == 'workspace':
        if _file(connection.manifest['run'][-1]) != source:
            raise ValueError('workspace is not running the bundled source')
    elif _file(connection.cwd / 'plugin.py').read_bytes() != source.read_bytes():
        raise ValueError(f'{kind} runtime copy differs from the bundled source')
    return source


def install(control):
    def observe(_root):
        runtime = control.backend.m3
        resources = Path(_m3_runtime.__file__).resolve().parents[2]
        records = [{'kind': 'core', 'path': str(_file(_m3_runtime.__file__))}]
        for kind, attribute in (('graph', 'graph_builtin'), ('schedule', 'schedule_builtin'),
                                ('workspace', 'workspace_builtin')):
            connection = getattr(runtime, attribute)
            if connection is None:
                raise ValueError(f'{kind} builtin is unavailable')
            records.append({'kind': kind, 'path': str(_plugin_source(resources, kind, connection))})
            if kind == 'graph':
                candidates = [part for part in connection.manifest['run']
                              if isinstance(part, str) and part.endswith('/project-control/projectctl.py')]
                if len(candidates) != 1:
                    raise ValueError('Graph controller source is unavailable')
                controller = _file(candidates[0])
                if not controller.is_relative_to(resources):
                    raise ValueError('Graph controller is outside the product source root')
                records.append({'kind': 'controller', 'path': str(controller)})
        return records

    control.observers['load_sources'] = observe
