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
