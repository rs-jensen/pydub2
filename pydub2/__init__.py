import os
import warnings

_env = os.environ.get("PYDUB2_STRICT", "").strip().lower()
strict = _env in ("1", "true", "yes", "y", "on", "t")
if _env not in ("", "0", "false", "no", "n", "off", "f") and not strict:
    warnings.warn("PYDUB2_STRICT=%r is not a yes or a no, strict mode stays off. Use 1 or 0." % _env, RuntimeWarning)
del _env
max_duration: "float | None" = None
max_bytes: "float | None" = None
max_file_size: "float | None" = None
ffmpeg_timeout: "float | None" = None

from .audio_segment import AudioSegment as AudioSegment
from .utils import read_chapters as read_chapters
from .utils import read_cover as read_cover
from .utils import read_tags as read_tags

__version__ = "0.2.1"
