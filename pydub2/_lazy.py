import importlib
import types


class Lazy(types.ModuleType):
    """A module that is imported on first use. import pydub2 stays faster than import pydub this way."""

    def __getattr__(self, key):
        return getattr(importlib.import_module(self.__name__), key)

    def __setattr__(self, key, value):
        setattr(importlib.import_module(self.__name__), key, value)

    def __delattr__(self, key):
        delattr(importlib.import_module(self.__name__), key)
