# pytest-envmiss

Tells you when a test set an environment variable that nothing read.

```python
# shop/config.py
import os
API_URL = os.getenv("API_URL", "https://api.example.com")   # copied once

# test_client.py
def test_client(monkeypatch):
    monkeypatch.setenv("API_URL", "http://localhost:9")     # too late
    Client().ping()                                         # still uses the old URL
```

This test can pass while talking to the wrong server. With the plugin
installed, pytest also says:

```
EnvMissWarning: 'API_URL' was changed by this test but had no effect on shop/config.py:3, which read it at import. Nothing read it again while it was changed
```

It does not guess from your source. It records which variables your modules
read while they were being imported, and reports a test only if it changes one
of them and nothing reads it again. Values are never printed.

The same goes for paths built at import. `os.path.expanduser("~/.toolrc")` at
the top of a module reads `HOME` once, so a fixture that points `HOME` at a
temporary folder afterwards leaves the tool reading your real file.

## Install

```
pip install .
```

pytest picks it up by itself. It follows `monkeypatch.setenv`,
`monkeypatch.delenv`, `monkeypatch.setitem` and `delitem` on `os.environ`, and
`mock.patch.dict(os.environ, ...)` (which `mocker.patch.dict` uses). It also
follows direct assignment and deletion, `os.environ["X"] = value` and
`del os.environ["X"]`, and `os.environ.pop`, `update`, `setdefault`, and `clear`
from test files and `conftest.py` during function-scoped
fixture setup and the test itself. Restoring a variable to its value at the
start of the test does not count as a new change, and neither does a
`clear` whose values are put back; an unread temporary change
can still be reported.

## Options

- `--envmiss=warn` (default), `fail` or `off`. The same values work as the
  `envmiss` ini setting. With `-W error`, a reported test fails.
- `envmiss_ignore`, an ini list of variable names (globs) never to report.
- `@pytest.mark.allow_unread_env` silences one test.

## When it stays quiet on purpose

- The variable is read again while it is changed, by your code or a library:
  a function reads it when called, the module is reloaded, or it is imported for
  the first time.
- The module that copied it is run again while it is changed, for example with
  `importlib.reload`, even if this time a branch never reaches the read. Running its
  file again some other way, such as with `runpy`, counts too.
- The test sets it to what the import already saw.
- The test starts a child process, which gets the environment without Python
  reading it.
- No module of yours read it at import.

On POSIX, reads through `os.environb` and `os.getenvb` count the same way as
reads through `os.environ` and `os.getenv`. Writes through `os.environb` are
not tracked.

## What it cannot see

- Values cached after import, such as a settings function under
  `functools.lru_cache` that an earlier test already called.
- A library that reads the whole environment at import (for example a settings
  class built from `os.environ`) may not be counted as reading a given name.
- Modules of installed, non-editable packages, and anything outside pytest's
  root directory.
- A test that replaces `os.environ` itself, with a plain dict for example.
  What it writes to or reads from the replacement is not followed; changes to the
  real environment are still judged.
- Direct writes from non-test helper modules, wider-than-function fixtures,
  or fixture teardown; writes via
  `os.environb` or `os.putenv`; and reads made by C code.
- Patching the copied value as well (`monkeypatch.setattr(config, "API_URL",
  ...)`) does not silence the report: the variable itself still went unread.
  Drop the `setenv`, or mark the test.
- A variable read once at import and also read elsewhere is reported when the
  test does not reach that other read. The message is still true for the value
  copied at import.
- Copying the whole environment during a test counts as reading every variable.
- Reads made by test code itself (test modules, `conftest.py` and anything
  under a `tests/` or `test/` directory) don't count. A test that sets such a
  variable and only reads it back, directly or through a test helper, is still
  reported.

Tested on Python 3.9, 3.10, 3.12, 3.13 and 3.15.

MIT license.
