import ast
import pathlib
import sys
import typing

import pydub2
from pydub2 import effects, generators, playback, silence, utils
from pydub2.audio_segment import AudioSegment

PKG = pathlib.Path(pydub2.__file__).parent

# pydub's own helpers in utils, the rest there is internal
UTILS = {
    "get_frame_width", "get_array_type", "get_min_max_value", "db_to_float", "ratio_to_db", "register_pydub_effect",
    "make_chunks", "which", "get_encoder_name", "get_player_name", "get_prober_name", "fsdecode", "get_extra_info",
    "mediainfo_json", "mediainfo", "cache_codecs", "get_supported_codecs", "get_supported_decoders",
    "get_supported_encoders", "stereo_to_ms", "ms_to_stereo", "read_tags",
}
PUBLIC = ["audio_segment.py", "effects.py", "scipy_effects.py", "silence.py", "generators.py", "playback.py",
          "logging_utils.py"]


def _public_defs(name):
    tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
    for node in tree.body:
        if name == "audio_segment.py" and getattr(node, "name", None) != "AudioSegment":
            # the wav helpers there are internal
            continue
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            if name != "utils.py" or node.name in UTILS:
                yield node.name, node
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            for m in node.body:
                if isinstance(m, ast.FunctionDef) and (not m.name.startswith("_") or m.name.startswith("__")) \
                        and m.name not in ("__reduce_ex__", "ffmpeg"):
                    yield node.name + "." + m.name, m


def test_package_says_it_is_typed():
    assert (PKG / "py.typed").is_file()


def test_public_api_is_annotated():
    missing = []
    for name in PUBLIC + ["utils.py"]:
        for qual, fn in _public_defs(name):
            a = fn.args
            params = a.posonlyargs + a.args + a.kwonlyargs + [x for x in (a.vararg, a.kwarg) if x]
            for p in params:
                if p.arg not in ("self", "cls") and p.annotation is None:
                    missing.append("%s %s(%s)" % (name, qual, p.arg))
            if fn.returns is None:
                missing.append("%s %s return" % (name, qual))
    assert not missing, missing


def test_hints_resolve_at_runtime():
    # typing.get_type_hints is what pydantic and the like call, it has to work on 3.9 too
    import numpy
    ns = {"AudioSegment": AudioSegment, "numpy": numpy}
    for mod in (effects, generators, playback, silence, utils):
        for name in dir(mod):
            obj = getattr(mod, name)
            if callable(obj) and getattr(obj, "__module__", None) == mod.__name__ and not name.startswith("_"):
                typing.get_type_hints(obj, localns=ns)
    for name, obj in vars(AudioSegment).items():
        obj = getattr(obj, "__func__", getattr(obj, "fget", obj))
        if callable(obj):
            typing.get_type_hints(obj, localns=ns)
    assert typing.get_type_hints(AudioSegment.from_file, localns=ns)["return"] is AudioSegment
    assert typing.get_type_hints(silence.detect_silence, localns=ns)["return"] == typing.List[typing.List[int]]


def test_effects_keep_their_hints_when_registered():
    # the decorator returns the function, so a type checker sees the effect's own signature
    assert AudioSegment.normalize is effects.normalize
    assert effects.normalize.__annotations__["return"] == "AudioSegment"



def test_type_checkers_see_every_effect_as_a_method():
    # effects.py sets the effects on AudioSegment at import, the class repeats their signatures under TYPE_CHECKING
    def sig(fn):
        a = fn.args
        return ast.dump(ast.arguments(a.posonlyargs, a.args[1:], a.vararg, a.kwonlyargs, a.kw_defaults, a.kwarg,
                                      a.defaults)), ast.dump(fn.returns)

    effects_py = ast.parse((PKG / "effects.py").read_text(encoding="utf-8"))
    want = {n.name: sig(n) for n in effects_py.body if isinstance(n, ast.FunctionDef)
            and any(getattr(d, "id", None) == "register_pydub_effect" for d in n.decorator_list)}
    cls = next(n for n in ast.parse((PKG / "audio_segment.py").read_text(encoding="utf-8")).body
               if isinstance(n, ast.ClassDef) and n.name == "AudioSegment")
    block = next(n for n in cls.body if isinstance(n, ast.If) and getattr(n.test, "id", None) == "TYPE_CHECKING")
    assert all(fn.args.args[0].arg == "self" for fn in block.body)
    assert {fn.name: sig(fn) for fn in block.body} == want
    assert set(want) <= set(vars(AudioSegment))
