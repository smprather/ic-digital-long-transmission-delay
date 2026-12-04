from pathlib import Path


class ConfigError(Exception):
    """The config file is missing a key or a value has the wrong type."""


class RouteError(Exception):
    """The requested route cannot be built."""


class SimulationFailed(Exception):
    """An ngspice run did not produce a usable measurement."""

    def __init__(self, message: str, log_paths: list[Path] | None = None):
        super().__init__(message)
        self.log_paths: list[Path] = list(log_paths or [])
