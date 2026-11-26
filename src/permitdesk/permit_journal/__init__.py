"""许可追溯。"""


def __getattr__(name):
    if not name.startswith("_"):
        from ..sample_release import core
        if hasattr(core, name):
            return getattr(core, name)
    raise AttributeError(name)
