"""Govee thermometer and hygrometer support."""

__all__ = ["GoveeThermometerHygrometer", "Measurement"]


def __getattr__(name):
    """Load public classes lazily without importing the CLI on package import."""
    if name in __all__:
        from .govee_h5075 import GoveeThermometerHygrometer, Measurement
        return {
            "GoveeThermometerHygrometer": GoveeThermometerHygrometer,
            "Measurement": Measurement,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
