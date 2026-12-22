"""
Python's audioop, None when there is none. A module of its own so only one thread imports it: all threads share the warning
filters, and two that change them at the same time can leave every warning of the program turned off.
"""
import warnings

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        import audioop
    except ImportError:
        audioop = None  # type: ignore[assignment]
