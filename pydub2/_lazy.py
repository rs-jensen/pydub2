import importlib


class Lazy:
    """A module that is imported on first use. import pydub2 stays faster than import pydub this way."""

    def __init__(self, name):
        object.__setattr__(self, "_name", name)

    def __getattr__(self, key):
        return getattr(importlib.import_module(self._name), key)

    def __setattr__(self, key, value):
        setattr(importlib.import_module(self._name), key, value)

    def __delattr__(self, key):
        delattr(importlib.import_module(self._name), key)
