import os
import sys
from importlib.metadata import PackageNotFoundError, version

try:
    from ._system import path as _system
except ImportError:
    _system = None
# the bundled LAME fills its tables once, a system one refills them while other encoders read them
patched = _system is None
if patched:
    lame_version = "3.100"
else:
    import ctypes
    _get = ctypes.CDLL(_system).get_lame_short_version
    _get.restype = ctypes.c_char_p
    lame_version = _get().decode()
try:
    __version__ = version("pydub2-mp3")
except PackageNotFoundError:
    __version__ = "0+unknown"


def path():
    if _system is not None:
        return _system
    ext = {"win32": ".dll", "darwin": ".dylib"}.get(sys.platform, ".so")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "libmp3lame" + ext)
