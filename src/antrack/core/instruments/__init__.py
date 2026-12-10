"""Instrument backends with lazy loading for optional SDR dependencies."""

from __future__ import annotations

from importlib import import_module

__all__ = ["SdrClient"]


def __getattr__(name: str):
    if name == "SdrClient":
        return import_module("antrack.core.instruments.sdr_client").SdrClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
