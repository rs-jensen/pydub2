import functools
import sys
import warnings

class PydubException(Exception):
    """
    Base class for any Pydub exception
    """

    format = reason = hint = None


class TooManyMissingFrames(PydubException):
    pass


class InvalidDuration(PydubException):
    pass


class InvalidTag(PydubException):
    pass


class InvalidID3TagVersion(PydubException):
    pass


class CouldntDecodeError(PydubException):
    pass


class CouldntEncodeError(PydubException):
    pass


class MissingAudioParameter(PydubException):
    pass


class FFmpegNeeded(CouldntDecodeError, FileNotFoundError):
    # a wav, flac, mp3, ogg or opus file only ffmpeg reads, pydub raises FileNotFoundError when ffmpeg is missing
    pass


def tagged(e, format=None, reason=None, hint=None):
    # for tools: what was sniffed, a short stable code and the command that fixes it
    e.format, e.reason, e.hint = format, reason, hint
    return e


@functools.lru_cache(None)
def _value_error():
    # a ValueError that `except audioop.error` and `except wave.Error` catch too, as pydub raises those
    bases = [ValueError]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            import audioop
            bases.append(audioop.error)
        except ImportError:
            pass
    import wave
    bases.append(wave.Error)
    cls = type("AudioopError", tuple(bases), {"__module__": __name__})
    return cls


def __getattr__(name):
    # pickle finds the class by its name
    if name == "AudioopError":
        return _value_error()
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
