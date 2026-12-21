# Is pydub still maintained?

Changes are being merged again. As of 2026-12-21:

- The latest release on PyPI is [0.25.1](https://pypi.org/project/pydub/), from March 2021.
- Support for Python 3.13 was [merged on GitHub](https://github.com/jiaaro/pydub/pull/910) on 2026-12-09. It is not in a PyPI release yet.
- The author wrote in [January 2025](https://github.com/jiaaro/pydub/issues/827) that he does not expect to have time for pydub soon, and that others can merge pull requests.

If pydub works for you, stay on it.

## pydub on Python 3.13 or newer

With the release on PyPI, install the `audioop` module it needs:

    pip install audioop-lts

Or install pydub from GitHub, which pulls it in:

    pip install git+https://github.com/jiaaro/pydub

## Other choices

pydub2 is a separate project with the same API, and I maintain it. It is for the cases where installing ffmpeg is a problem, pydub is too slow or uses too much memory, or the files are too long to load. It is young and has one maintainer. It is not affiliated with pydub. See [moving from pydub](migrating.md).

There are also forks and other libraries, see the [comparison](comparison.md).
