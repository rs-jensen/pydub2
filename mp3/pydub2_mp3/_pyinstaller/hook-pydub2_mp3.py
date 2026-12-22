# PyInstaller finds no library that ctypes loads by its path
import pydub2_mp3

binaries = [(pydub2_mp3.path(), "pydub2_mp3")] if pydub2_mp3.patched else []
