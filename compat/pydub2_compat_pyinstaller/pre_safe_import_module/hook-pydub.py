# a packed app reads no .pth file, without this PyInstaller packs the real pydub, or none
import os


def pre_safe_import_module(api):
    if os.environ.get("PYDUB2_COMPAT") != "0":
        api.add_alias_module("pydub2", "pydub")
