import logging
from typing import Any, Optional, Union

converter_logger = logging.getLogger("pydub.converter")


def log_conversion(conversion_command: Any) -> None:
    converter_logger.debug("subprocess.call(%s)", repr(conversion_command))


def log_subprocess_output(output: Optional[Union[str, bytes]]) -> None:
    if output:
        for line in output.rstrip().splitlines():
            converter_logger.debug('subprocess output: %s', line.rstrip())
