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


class Cancelled(SimulationFailed):
    """The run was cancelled; it says nothing about the route."""


class MeasurementMissing(SimulationFailed):
    """A measurement found no crossing; a longer stop time may fix it."""


class PlanError(Exception):
    """A sweep file or plan is invalid; the message starts with the dotted key."""
