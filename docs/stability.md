# What stays the same between releases

pydub2 is before 1.0, so some things can still change. This page says which.

## Stable

- The API of pydub 0.25.1. Every class, function and argument pydub has keeps working with the same meaning. I don't remove or rename any of them, also not after 1.0.
- What pydub 0.25.1 gives for a call is the reference. When pydub2 gives something else and [differences.md](differences.md) does not list it, that is a bug.
- Strict mode (`pydub2.strict = True` or `PYDUB2_STRICT=1`) sends loads and exports through ffmpeg with the command lines pydub uses, so the samples are pydub's on the same machine.
- wav, flac and aiff load to the same samples in every release and on every platform. So do the effects, resampling, `time_stretch`, `pitch_shift` and `loudness` for the same input. A test with fixed hashes checks that.

## Can change before 1.0

- The samples the built in mp3, ogg and opus decoders give, for example when a codec library is updated or a decoder is made to match ffmpeg better. The length stays the same.
- The bytes of lossy exports (mp3, ogg, opus, webm).
- The things pydub2 adds on top of pydub, like `stream`, `read_tags`, `time_stretch` or the speech detection: their arguments and results can still change.
- Which files load without ffmpeg. More formats move into pydub2 over time, and a damaged file the built in decoder can't handle the way ffmpeg does goes to ffmpeg.

Every change like this is in [CHANGELOG.md](https://github.com/rs-jensen/pydub2/blob/main/CHANGELOG.md), and a change to the decoded samples says so.

## How a change is announced

When I remove or change something pydub2 added, it first gives a `DeprecationWarning` for at least one minor release (for example all of 0.3) and the changelog says what to use instead. Then it goes in the next minor release.
