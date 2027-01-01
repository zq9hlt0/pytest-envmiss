import os

import pytest

pytest_plugins = ["pytester"]

CONFIG = """
import os

URL = os.getenv("API_URL", "http://localhost")
DEBUG = "APP_DEBUG" in os.environ


class Settings:
    region = os.environ.get("REGION")


def load(name):
    return os.environ.get(name)


TOKEN = load("API_TOKEN")


def url():
    return URL


def timeout():
    return os.environ.get("TIMEOUT", "1")
"""


@pytest.fixture
def app(pytester, monkeypatch):
    for name in ("API_URL", "APP_DEBUG", "REGION", "API_TOKEN", "TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    package = pytester.path / "app"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "config.py").write_text(CONFIG)
    pytester.syspathinsert()
    return pytester


def run(app, body, *args):
    app.makepyfile(test_app="import importlib, os, subprocess, sys\n"
                   "from unittest import mock\nimport pytest\n"
                   "from app import config\n" + body)
    return app.runpytest_subprocess("-p", "no:cacheprovider", *args)


@pytest.mark.parametrize("name, line", [
    ("API_URL", 4), ("APP_DEBUG", 5), ("REGION", 9), ("API_TOKEN", 13)])
def test_reports_a_variable_read_at_import(app, name, line):
    result = run(app, "def test_a(monkeypatch):\n"
                 "    monkeypatch.setenv(%r, 'x')\n    config.url()\n" % name)
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'%s' was changed*app?config.py:%d,*" % (name, line)])


@pytest.mark.parametrize("body", [
    "@mock.patch.dict(os.environ, {'API_URL': 'x'})\ndef test_a():\n    config.url()\n",
    "def test_a():\n    with mock.patch.dict('os.environ', API_URL='x'):\n        config.url()\n",
    "def test_a():\n    with pytest.MonkeyPatch.context() as mp:\n"
    "        mp.setenv('API_URL', 'x')\n        config.url()\n",
    "@pytest.fixture\ndef env(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n"
    "def test_a(env):\n    config.url()\n",
    # the test reading it back says nothing about the code under test
    "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n"
    "    assert os.environ['API_URL'] == 'x'\n",
])
def test_reports_every_way_of_setting_it(app, body):
    result = run(app, body)
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*"])


@pytest.mark.parametrize("body", [
    # read again when called
    "def test_a(monkeypatch):\n    monkeypatch.setenv('TIMEOUT', '5')\n    config.timeout()\n",
    # the module is imported again while the variable is set
    "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n    importlib.reload(config)\n",
    # never read at import
    "def test_a(monkeypatch):\n    monkeypatch.setenv('OTHER', 'x')\n",
    # the same as what the import saw
    "def test_a(monkeypatch):\n    monkeypatch.delenv('API_URL', raising=False)\n",
    # a child process inherits it without Python reading it
    "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n"
    "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n",
    # not the environment
    "def test_a(monkeypatch):\n    monkeypatch.setitem({}, 'API_URL', 'x')\n"
    "    with mock.patch.dict({}, API_URL='x'):\n        pass\n",
    "@pytest.mark.allow_unread_env\ndef test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n",
])
def test_stays_quiet(app, body):
    result = run(app, body, "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.skipif(not os.supports_bytes_environ, reason="no bytes environment")
@pytest.mark.parametrize("lookup", ["os.environb[b'API_URL']", "os.getenvb(b'API_URL')"])
def test_bytes_read_by_product_counts_as_a_reread(app, lookup):
    (app.path / "app" / "bytes_config.py").write_text(
        "import os\n\ndef url():\n    return %s\n" % lookup)
    result = run(app, "from app import bytes_config\n"
                 "def test_a(monkeypatch):\n"
                 "    monkeypatch.setenv('API_URL', 'updated')\n"
                 "    assert bytes_config.url() == b'updated'\n", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.skipif(not os.supports_bytes_environ, reason="no bytes environment")
def test_bytes_read_at_import_is_reported_even_if_the_test_reads_it(app):
    (app.path / "app" / "bytes_config.py").write_text(
        r'''import os

CACHED = os.getenvb(b'ENVMISS_BYTES_\xff')
''')
    result = run(app, r'''from app import bytes_config

def test_a(monkeypatch):
    key = b'ENVMISS_BYTES_\xff'
    monkeypatch.setenv(os.fsdecode(key), 'updated')
    assert os.environb[key] == b'updated'
''')
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*ENVMISS_BYTES_* was changed*app?bytes_config.py:3,*"])


def test_a_fixture_value_read_by_the_test_call_stays_quiet(app):
    result = run(app, "@pytest.fixture\ndef env(monkeypatch):\n"
                 "    monkeypatch.setenv('TIMEOUT', '5')\n"
                 "def test_a(env):\n    config.timeout()\n", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_one_test_does_not_leak_into_the_next(app):
    result = run(app, "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n"
                 "def test_b():\n    pass\n", "--envmiss=fail")
    result.assert_outcomes(failed=1, passed=1)


def test_an_import_made_by_conftest_is_seen(app):
    app.makeconftest("from app import config\n")
    result = run(app, "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n")
    result.assert_outcomes(passed=1, warnings=1)


def test_a_library_read_during_the_test_counts(app):
    lib = app.path / "site-packages" / "lib"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("import os\n\ndef read():\n    return dict(os.environ)\n")
    result = run(app, "sys.path.insert(0, 'site-packages')\nimport lib\n"
                 "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n"
                 "    lib.read()\n", "--envmiss=fail")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("args, outcomes", [
    (("--envmiss=off",), {"passed": 1, "warnings": 0}),
    (("--envmiss=fail",), {"failed": 1}),
    (("-W", "error"), {"failed": 1}),
    (("-o", "envmiss_ignore=API_*", "--envmiss=fail"), {"passed": 1}),
])
def test_options(app, args, outcomes):
    result = run(app, "def test_a(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n", *args)
    result.assert_outcomes(**outcomes)


def test_values_are_never_printed(app, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "s3cret-before")
    result = run(app, "def test_a(monkeypatch):\n    monkeypatch.setenv('API_TOKEN', 's3cret-after')\n")
    result.assert_outcomes(passed=1, warnings=1)
    assert "s3cret" not in result.stdout.str()


def test_a_home_directory_expanded_at_import(app, monkeypatch):
    (app.path / "app" / "paths.py").write_text(
        "import os\n\nRC = os.path.expanduser('~/.toolrc')\n")
    monkeypatch.setenv("HOME", str(app.path / "real"))
    result = run(app, "from app import paths\ndef test_a(monkeypatch):\n"
                 "    monkeypatch.setenv('HOME', 'elsewhere')\n")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'HOME' was changed*app?paths.py:3,*"])


def test_a_spawned_process_counts_as_reading(app):
    result = run(app, """
from concurrent.futures import ProcessPoolExecutor
import multiprocessing

def test_a(monkeypatch):
    monkeypatch.setenv("API_URL", "x")
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(1, mp_context=context) as pool:
        assert pool.submit(os.getenv, "API_URL").result() == "x"
""")
    result.assert_outcomes(passed=1, warnings=0)


def test_a_reload_updates_what_the_module_holds(app):
    result = run(app, """
def test_a(monkeypatch):
    monkeypatch.setenv("API_URL", "x")
    importlib.reload(config)

def test_b(monkeypatch):
    monkeypatch.setenv("API_URL", "x")
    assert config.url() == "x"
""")
    result.assert_outcomes(passed=2, warnings=0)


def test_an_inprocess_run_leaves_the_outer_one_watching(app):
    result = run(app, """
def test_a(pytester):
    pytester.makepyfile("def test_inner(): pass")
    pytester.runpytest_inprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)

def test_b(monkeypatch):
    monkeypatch.setenv("API_URL", "x")
    config.load("API_URL")

def test_c(monkeypatch):
    monkeypatch.setenv("REGION", "x")
""", "-p", "pytester")
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["*'REGION' was changed*on app?config.py:9,*"])
    result.stdout.no_fnmatch_line("*'API_URL' was changed*")


@pytest.mark.parametrize("body", [
    "os.environ['API_URL'] = 'test'",
    "del os.environ['API_URL']",
    "os.environ['API_URL'] = 'test'\n    os.environ['API_URL'] = 'original'",
])
def test_reports_unread_direct_writes(app, monkeypatch, body):
    monkeypatch.setenv("API_URL", "original")
    result = run(app, "def test_a():\n    " + body + "\n")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])


def test_direct_write_that_is_read_and_restored_stays_quiet(app):
    result = run(app, """
os.environ['API_URL'] = 'runtime'  # different from what the import saw

def test_a():
    previous = os.environ['API_URL']
    try:
        os.environ['API_URL'] = 'test'
        assert config.load('API_URL') == 'test'
    finally:
        os.environ['API_URL'] = previous
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_only_the_unread_change_is_reported_before_a_direct_delete(app):
    result = run(app, """
def test_a():
    os.environ['API_URL'] = 'test'
    del os.environ['API_URL']
""")
    result.assert_outcomes(passed=1, warnings=1)


def test_fixture_restoration_across_tests_is_not_a_new_change(app):
    result = run(app, """
os.environ['API_URL'] = 'runtime'

@pytest.fixture(scope='module')
def change():
    previous = os.environ['API_URL']
    os.environ['API_URL'] = 'fixture'
    yield
    os.environ['API_URL'] = previous

def test_a(change):
    assert config.load('API_URL') == 'fixture'

def test_b(change):
    pass
""", "--envmiss=fail")
    result.assert_outcomes(passed=2, warnings=0)


def test_failed_and_noop_writes_are_not_changes(app):
    result = run(app, """
os.environ['API_URL'] = 'runtime'

def test_a():
    with pytest.raises(TypeError):
        os.environ['API_URL'] = None
    os.environ['API_URL'] = 'runtime'
    with pytest.raises(KeyError):
        del os.environ['APP_DEBUG']
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_direct_fixture_deletion_is_seen_in_the_test(app, monkeypatch):
    monkeypatch.setenv("API_URL", "original")
    app.makeconftest("""
import os
import pytest

@pytest.fixture
def remove_api_url():
    before = os.environ['API_URL']
    del os.environ['API_URL']
    yield
    os.environ['API_URL'] = before
""")
    result = run(app, """
def test_not_read(remove_api_url):
    assert config.url() == 'original'

def test_read(remove_api_url):
    assert config.load('API_URL') is None
""")
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(["*test_not_read*", "*'API_URL' was changed*"])


@pytest.mark.parametrize("change", [
    "before = os.environ.pop('API_URL')",
    "before = os.environ['API_URL']; os.environ.update(API_URL='test')",
])
def test_restore_after_mapping_methods(app, change):
    result = run(app, """
os.environ['API_URL'] = 'runtime'  # different from what the import saw

def test_a():
    %s
    config.load('API_URL')
    os.environ['API_URL'] = before
""" % change, "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_direct_writes_in_wide_fixture_are_not_attributed_to_first_test(app):
    result = run(app, """
@pytest.fixture(scope='session')
def shared():
    os.environ['API_URL'] = 'session'
    yield
    del os.environ['API_URL']

def test_not_read(shared):
    pass

def test_read(shared):
    assert config.load('API_URL') == 'session'
""", "--envmiss=fail")
    result.assert_outcomes(passed=2, warnings=0)


def test_patch_dict_exit_judges_direct_writes_that_it_undoes(app):
    result = run(app, """
def test_a():
    with mock.patch.dict(os.environ):
        os.environ['API_URL'] = 'test'
        assert config.url() == 'http://localhost'
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])


@pytest.mark.parametrize("fixture_write", [
    "os.environ['API_URL'] = 'session'",
    "del os.environ['API_URL']",
])
def test_restore_to_value_left_by_wide_fixture(app, monkeypatch, fixture_write):
    monkeypatch.setenv('API_URL', 'original')
    result = run(app, """
@pytest.fixture(scope='session')
def shared():
    %s

def test_a(shared):
    prior = os.environ.get('API_URL')
    try:
        os.environ['API_URL'] = 'temporary'
        assert config.load('API_URL') == 'temporary'
    finally:
        if prior is None:
            del os.environ['API_URL']
        else:
            os.environ['API_URL'] = prior
""" % fixture_write, "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.parametrize("method,initial", [
    ("os.environ.pop('API_URL')", "original"),
    ("os.environ.update(API_URL='test')", None),
    ("os.environ.setdefault('API_URL', 'test')", None),
])
def test_reports_unread_mapping_method(app, monkeypatch, method, initial):
    if initial is not None:
        monkeypatch.setenv('API_URL', initial)
    result = run(app, f"""
def test_a():
    prior = os.environ.copy()
    try:
        {method}
    finally:
        if 'API_URL' in prior:
            os.environ.update(prior)
        else:
            os.environ.pop('API_URL')
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])


def test_mapping_methods_are_quiet_after_a_live_read_and_restore(app):
    result = run(app, """
os.environ['API_URL'] = 'runtime'

def test_pop_and_restore():
    saved = os.environ.pop('API_URL')
    assert config.load('API_URL') is None
    os.environ.setdefault('API_URL', saved)

def test_clear_and_restore():
    saved = os.environ.copy()
    os.environ.clear()
    try:
        assert config.load('API_URL') is None
    finally:
        os.environ.update(saved)
""", "--envmiss=fail")
    result.assert_outcomes(passed=2, warnings=0)


def test_mapping_methods_that_do_not_change_environment_stay_quiet(app):
    result = run(app, """
os.environ['API_URL'] = 'runtime'

def test_a():
    assert os.environ.setdefault('API_URL', 'unused') == 'runtime'
    os.environ.update(API_URL='runtime')
    assert os.environ.pop('APP_DEBUG', None) is None
    with pytest.raises(KeyError):
        os.environ.pop('APP_DEBUG')
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_partial_mapping_update_before_an_error_is_seen(app):
    result = run(app, """
def test_a():
    with pytest.raises(TypeError):
        os.environ.update([('API_URL', 'ok'), ('TYPE_ERROR', None)])
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*"])


def test_session_mapping_writes_are_not_attributed_to_first_test(app):
    result = run(app, """
@pytest.fixture(scope='session')
def shared():
    os.environ.update(API_URL='session')
    yield
    os.environ.pop('API_URL')

def test_a(shared):
    prior = os.environ.copy()
    os.environ.clear()
    try:
        assert config.load('API_URL') is None
    finally:
        os.environ.update(prior)

def test_b(shared):
    assert config.load('API_URL') == 'session'
""", "--envmiss=fail")
    result.assert_outcomes(passed=2, warnings=0)


def test_clear_keeps_an_unread_change_that_it_undoes(app):
    result = run(app, """
def test_a():
    prior = os.environ.copy()
    os.environ.update(API_URL='test')
    try:
        os.environ.clear()
    finally:
        os.environ.update(prior)
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*"])


def test_clear_and_put_back_is_a_restore(app, monkeypatch):
    monkeypatch.setenv('API_URL', 'original')
    result = run(app, """
def test_a():
    prior = os.environ.copy()
    os.environ.clear()
    os.environ.update(prior)
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


def test_clear_without_putting_back_is_reported(app, monkeypatch):
    monkeypatch.setenv('API_URL', 'original')
    result = run(app, """
def test_a():
    os.environ.clear()
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*"])


def test_failed_clear_does_not_settle_a_value_still_in_use(app):
    result = run(app, """
def test_a():
    os.environ['API_URL'] = 'test'
    with pytest.raises(TypeError):
        os.environ.clear('no arguments allowed')
    assert config.load('API_URL') == 'test'
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


# popitem() takes whichever name comes first, so leave only API_URL. The rest go
# back afterwards without being seen; API_URL stays as the write left it.
ONLY_API_URL = """
def test_a():
    others = {k: v for k, v in os.environ._data.items()
              if os.environ.decodekey(k) != 'API_URL'}
    for key in others:
        del os.environ._data[key]
    try:
        %s
    finally:
        os.environ._data.update(others)
"""


def test_reports_an_unread_union_update(app):
    result = run(app, """
def test_a():
    os.environ |= {'API_URL': 'test'}
""")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])


def test_reports_an_unread_popitem(app, monkeypatch):
    monkeypatch.setenv("API_URL", "original")
    result = run(app, ONLY_API_URL % "assert os.environ.popitem() == ('API_URL', 'original')")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])


@pytest.mark.parametrize("write", ["env |= {'API_URL': 'test'}", "env.popitem()"])
def test_union_update_and_popitem_from_a_helper_module_stay_quiet(app, monkeypatch, write):
    monkeypatch.setenv("API_URL", "original")
    (app.path / "app" / "helper.py").write_text(
        "import os\n\ndef write():\n    env = os.environ\n    %s\n" % write)
    result = run(app, "from app import helper\n" + ONLY_API_URL % "helper.write()",
                 "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.parametrize("replace", [
    "    monkeypatch.setattr('os.environ', {'X': '1'})\n",
    "    monkeypatch.setattr(os, 'environ', {'X': '1'})\n",
    "    mock.patch.object(os, 'environ', {'X': '1'}).start()\n",
])
def test_a_replaced_environ_does_not_break_the_run(app, replace):
    # Flask's tests swap in a plain dict; pytest used to stop with INTERNALERROR.
    result = run(app, "def test_a(monkeypatch):\n" + replace +
                 "    monkeypatch.setitem(os.environ, 'X', '2')\n"
                 "    with mock.patch.dict(os.environ, {'Y': '1'}):\n        pass\n"
                 "    monkeypatch.delitem(os.environ, 'X')\n"
                 "    mock.patch.stopall()\n"
                 "def test_b(monkeypatch):\n    monkeypatch.setenv('API_URL', 'x')\n")
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*app?config.py:4,*"])
    result.stdout.no_fnmatch_line("*INTERNALERROR*")


def test_an_unread_change_made_before_environ_is_replaced_is_reported(app):
    result = run(app, "def test_a(monkeypatch):\n"
                 "    monkeypatch.setenv('API_URL', 'x')\n"
                 "    monkeypatch.setattr(os, 'environ', {})\n")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*'API_URL' was changed*"])


def test_environ_replaced_by_a_module_fixture(app):
    result = run(app, "@pytest.fixture(scope='module', autouse=True)\n"
                 "def fake():\n    with mock.patch.object(os, 'environ', {}):\n        yield\n"
                 "def test_a():\n    pass\n"
                 "def test_b():\n    with mock.patch.dict(os.environ, {'Y': '1'}):\n        pass\n")
    result.assert_outcomes(passed=2, warnings=0)


BRANCH = """
import os
if os.getenv("MODE") == "on" and os.getenv("EXTRA"):
    pass
"""


def branch_app(app):
    (app.path / "app" / "branch.py").write_text(BRANCH)
    (app.path / "app" / "other.py").write_text("")


def test_a_reload_that_skips_the_read_stays_quiet(app, monkeypatch):
    monkeypatch.setenv("MODE", "on")
    monkeypatch.delenv("EXTRA", raising=False)
    branch_app(app)
    result = run(app, """
from app import branch

def test_a(monkeypatch):
    monkeypatch.setenv("MODE", "off")
    monkeypatch.setenv("EXTRA", "x")
    importlib.reload(branch)
""", "--envmiss=fail")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.parametrize("body", [
    # run again before the change, not after it
    "    importlib.reload(branch)\n    monkeypatch.setenv('EXTRA', 'y')\n",
    # changed again after the reload
    "    monkeypatch.setenv('EXTRA', 'y')\n    importlib.reload(branch)\n"
    "    monkeypatch.setenv('EXTRA', 'z')\n",
    # a different module is run again
    "    monkeypatch.setenv('EXTRA', 'y')\n    importlib.reload(other)\n",
])
def test_only_a_later_rerun_of_the_reading_module_counts(app, monkeypatch, body):
    monkeypatch.setenv("MODE", "on")
    monkeypatch.setenv("EXTRA", "x")
    branch_app(app)
    result = run(app, "from app import branch, other\n\ndef test_a(monkeypatch):\n" + body,
                 "--envmiss=fail")
    result.stdout.fnmatch_lines(["*'EXTRA' was changed*app?branch.py:3,*"])
    result.assert_outcomes(failed=1)
