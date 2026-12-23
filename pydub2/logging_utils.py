from typing import Any, Optional, Union

from ._lazy import Lazy

logging = Lazy("logging")


def __getattr__(name: str) -> Any:
    # made on first use, logging is slow to import. getLogger gives the same object to code that asks for it by name
    if name == "converter_logger":
        return logging.getLogger("pydub.converter")
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def _logger() -> Any:
    # one set on the module wins, like in pydub
    return globals().get("converter_logger") or logging.getLogger("pydub.converter")


def log_conversion(conversion_command: Any) -> None:
    _logger().debug("subprocess.call(%s)", repr(conversion_command))


def log_subprocess_output(output: Optional[Union[str, bytes]]) -> None:
    if output:
        for line in output.rstrip().splitlines():
            _logger().debug('subprocess output: %s', line.rstrip())


# import * gives the names __getattr__ makes too, as in pydub
__all__ = [n for n in dir() if not n.startswith("_")] + ["converter_logger"]
