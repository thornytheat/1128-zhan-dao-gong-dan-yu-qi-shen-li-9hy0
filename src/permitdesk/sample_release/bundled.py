"""Convenience entry point for the deterministic bundled workbench sample."""

from __future__ import annotations

from typing import Any

from .core import Release


def run_bundled_release(capacity: int = 8) -> Release:
    # Lazy import avoids a pipeline <-> sample_release import cycle.
    from ..pipeline import run

    result: dict[str, Any] = run(capacity)
    return Release({
        "sample_set_version": result["sample_set_version"],
        "sample_release": result["sample_release"],
        "next_shift": result["next_shift"],
        "next_rows": result["next_rows"],
    })


publish_bundled_release = run_bundled_release
bundled_release = run_bundled_release
