import ast
import inspect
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



def test_audio_segment_and_effects_have_docstrings():
    # help() and the hover in an editor show them
    missing = [q for name in ("audio_segment.py", "effects.py") for q, fn in _public_defs(name)
               if not q.split(".")[-1].startswith("__") and not ast.get_docstring(fn)]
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
    # a subclass gets its own type back, through a TypeVar bound to AudioSegment
    ret = typing.get_type_hints(AudioSegment.from_file, localns=ns)["return"]
    assert isinstance(ret, typing.TypeVar) and ret.__bound__ == typing.ForwardRef("AudioSegment")
    assert typing.get_type_hints(AudioSegment.fade_in, localns=ns)["return"] is ret
    assert typing.get_type_hints(silence.detect_silence, localns=ns)["return"] == typing.List[typing.List[int]]


def test_effects_keep_their_hints_when_registered():
    # the decorator returns the function, so a type checker sees the effect's own signature
    assert AudioSegment.normalize is effects.normalize
    assert effects.normalize.__annotations__["seg"] == effects.normalize.__annotations__["return"] == "_S"


def _declared_effects():
    tree = ast.parse((PKG / "audio_segment.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AudioSegment")
    block = next(n for n in cls.body if isinstance(n, ast.If) and ast.unparse(n.test) == "TYPE_CHECKING")
    return {f.name: f for f in block.body if isinstance(f, ast.FunctionDef)}


def test_effects_are_declared_for_type_checkers():
    declared = _declared_effects()
    loose = {"high_pass_filter", "low_pass_filter", "band_pass_filter", "eq"}
    registered = {n for n, f in vars(effects).items() if callable(f) and getattr(AudioSegment, n, None) is f}
    assert registered - loose == set(declared) - loose
    for name in registered - loose:
        a = declared[name].args
        want = list(inspect.signature(getattr(effects, name)).parameters.values())[1:]
        assert [p.arg for p in a.args[1:]] == [p.name for p in want], name
        assert [ast.unparse(p.annotation) for p in a.args[1:]] == [p.annotation for p in want], name
        defaults = [ast.literal_eval(d) for d in a.defaults]
        assert defaults == [p.default for p in want if p.default is not p.empty], name
        assert getattr(effects, name).__annotations__["return"] == "_S", name
    for name in declared:
        # on the class the effects give the type of the segment they are called on
        assert ast.unparse(declared[name].args.args[0].annotation) == ast.unparse(declared[name].returns) == "_S", name


def test_core_module_ships_a_stub_with_every_name():
    import _pydub2
    stub = pathlib.Path(_pydub2.__file__).with_name("_pydub2.pyi")
    tree = ast.parse(stub.read_text(encoding="utf-8"))
    names = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    assert names == {name for name in dir(_pydub2) if not name.startswith("_")}


def test_core_functions_name_their_arguments():
    # the stub and the TypeError text show these names instead of arg0, arg1
    import _pydub2
    stub = pathlib.Path(_pydub2.__file__).with_name("_pydub2.pyi")
    tree = ast.parse(stub.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name != "decode":
            assert not any(a.arg.startswith("arg") for a in node.args.posonlyargs + node.args.args), node.name
