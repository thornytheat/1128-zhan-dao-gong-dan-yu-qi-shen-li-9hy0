"""审理特征。"""


def __getattr__(name):
    if not name.startswith("_"):
        from ..sample_release import core, next_shift
        for module in (core, next_shift):
            if hasattr(module, name):
                return getattr(module, name)
    raise AttributeError(name)
