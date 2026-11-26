"""占道工单逾期审理。"""

from importlib import import_module


def __getattr__(name):
    if not name.startswith("_"):
        sample_release = import_module("permitdesk.sample_release")
        if hasattr(sample_release, name):
            return getattr(sample_release, name)
        if hasattr(sample_release.core, name):
            return getattr(sample_release.core, name)
    raise AttributeError(name)
