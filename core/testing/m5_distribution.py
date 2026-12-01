"""Optional test-control adapter; it registers each CLI's synthetic HOME for distribution."""
from core.backend import distribution_routes

CLI_ROOTS = 'cli_roots'
_MESSAGE = 'must map CLI names to existing directories within fixture_root, separate from data_dir'


def install(control, destination):
    """Register the `cli_roots` configurator; `destination` is the control's fixture-bound path check."""
    def configure(root, cli_roots):
        if not isinstance(cli_roots, dict) or not all(
                isinstance(cli, str) and cli.strip() and isinstance(home, str) for cli, home in cli_roots.items()):
            raise ValueError(CLI_ROOTS + ' ' + _MESSAGE)
        homes = {cli: destination(root, control.backend.data_dir, home, CLI_ROOTS)
                 for cli, home in cli_roots.items()}
        if not all(home.is_dir() for home in homes.values()):
            raise ValueError(CLI_ROOTS + ' ' + _MESSAGE)
        return lambda: distribution_routes.configure(control.backend, {cli: str(home) for cli, home in homes.items()})

    control.configurators[CLI_ROOTS] = configure
