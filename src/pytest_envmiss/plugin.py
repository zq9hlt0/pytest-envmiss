"""Notice when a test sets an environment variable that nothing reads.

`URL = os.getenv("API_URL")` at the top of a module copies the value once. A
later `monkeypatch.setenv("API_URL", ...)` changes the environment but not
`URL`, and the test can pass all the same. Rather than guess from the source,
this records which variables your modules really read while being imported, and
reports a test that changes one of them if nothing reads it again.
"""
import fnmatch
import os
import sys
from unittest import mock

import pytest
from _pytest.monkeypatch import MonkeyPatch

_Environ = type(os.environ)
# Frames that only pass a read on: os.getenv, Mapping.get and __contains__.
_PASS_THROUGH = {os.__file__, sys.modules["_collections_abc"].__file__, "<frozen os>",
                 "<frozen _collections_abc>"}
# Saving and restoring the environment reads it, which tells nothing about the
# code under test.
_TOOLS = tuple(os.path.dirname(sys.modules[name].__file__) + os.sep
               for name in ("_pytest", "pluggy", "unittest"))
# A child process gets the environment without Python reading it.
_SPAWNS = ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn",
           "os.fork")


class EnvMissWarning(pytest.PytestWarning):
    """A test changed an environment variable that had no effect."""


def _name(key):
    """The variable's name as the environment stores it (Windows ignores case)."""
    return os.environ.decodekey(os.environ.encodekey(key))


def _value(name):
    """The current value, without counting as a read."""
    raw = os.environ._data.get(os.environ.encodekey(name))
    return None if raw is None else os.environ.decodevalue(raw)


class Recorder:
    def __init__(self):
        self.root = None
        self.test_patterns = ["conftest.py"]
        self.at_import = {}     # name -> {(filename, line): value read}
        self.changed = {}       # name -> not read since the test changed it
        self.findings = {}
        self.in_test = False
        self._original = None
        self._audit_added = False
        self.owned = False

    def install(self):
        if self._original is not None:
            return
        original = self._original = _Environ.__getitem__
        recorder = self

        def __getitem__(environ, key):
            if environ is os.environ and isinstance(key, str):
                recorder.read(_name(key), sys._getframe(1))
            return original(environ, key)

        _Environ.__getitem__ = __getitem__

    def uninstall(self):
        if self._original is not None:
            _Environ.__getitem__ = self._original
            self._original = None
        self.in_test = False

    def read(self, name, frame):
        while frame is not None and frame.f_code.co_filename in _PASS_THROUGH:
            frame = frame.f_back
        if frame is None:
            return
        filename = frame.f_code.co_filename
        if filename.startswith(_TOOLS) or (not filename.startswith("<")
                                           and self._is_test_file(filename)):
            return
        self.changed.pop(name, None)
        # Was this read made while a module of yours was being imported?
        product, importing = None, False
        while frame is not None:
            filename = frame.f_code.co_filename
            if self._is_product(filename):
                if product is None:
                    product = frame
                if frame.f_code.co_name == "<module>":
                    importing = True
                    break
            frame = frame.f_back
        if importing:
            where = (product.f_code.co_filename, product.f_lineno)
            self.at_import.setdefault(name, {})[where] = _value(name)

    def _is_test_file(self, filename):
        parts = filename.replace("\\", "/").split("/")
        if "site-packages" in parts or "dist-packages" in parts:
            return False
        if self.root is not None:
            if not filename.startswith(self.root + os.sep):
                return False
            parts = filename[len(self.root) + 1:].replace("\\", "/").split("/")
        return ("tests" in parts[:-1] or "test" in parts[:-1]
                or any(fnmatch.fnmatch(parts[-1], p) for p in self.test_patterns))

    def _is_product(self, filename):
        # Before pytest_configure the root is unknown: use the start directory.
        root = self.root or os.getcwd()
        if filename.startswith("<") or not filename.startswith(root + os.sep):
            return False
        parts = filename[len(root) + 1:].replace("\\", "/").split("/")
        if "site-packages" in parts or "dist-packages" in parts:
            return False
        return not self._is_test_file(filename)

    def change(self, name):
        if self.in_test:
            self.changed[name] = True

    def settle(self, names=None):
        """Judge changes that are about to be undone, or all of them."""
        for name in list(self.changed if names is None else names):
            if not self.changed.pop(name, None):
                continue
            now = _value(name)
            for (filename, line), then in self.at_import.get(name, {}).items():
                if now != then:
                    if self.root and filename.startswith(self.root + os.sep):
                        filename = filename[len(self.root) + 1:]
                    self.findings[(name, filename, line)] = None

    def drain(self):
        found, self.findings, self.changed = list(self.findings), {}, {}
        return found

    def audit(self):
        if self._audit_added:
            return
        self._audit_added = True

        def hook(event, args):
            if self.in_test and self.changed and event in _SPAWNS:
                self.changed.clear()

        sys.addaudithook(hook)


# Installed when pytest loads the plugin, which is before it imports any
# conftest.py and, through it, your modules.
recorder = Recorder()
recorder.install()


def pytest_addoption(parser):
    parser.addoption(
        "--envmiss", choices=["warn", "fail", "off"], default=None,
        help="what to do when a changed variable is never read (default: warn)")
    parser.addini("envmiss", "warn, fail or off", default="warn")
    parser.addini("envmiss_ignore", "variable names (globs) never to report",
                  type="args", default=[])


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "allow_unread_env: do not report unread variables in this test")
    mode = config.getoption("--envmiss") or config.getini("envmiss")
    if mode not in ("warn", "fail", "off"):
        raise pytest.UsageError("envmiss must be warn, fail or off, not %r" % mode)
    if recorder.owned:
        return  # an in-process run inside this one: leave the outer run alone
    if mode == "off":
        recorder.uninstall()
        return
    recorder.owned = True
    recorder.install()
    recorder.audit()
    recorder.root = str(config.rootpath).rstrip("/\\")
    recorder.test_patterns = list(config.getini("python_files")) + ["conftest.py"]
    plugin = EnvMiss(mode, config.getini("envmiss_ignore"))
    config.pluginmanager.register(plugin, "envmiss-session")
    plugin.hook()


class EnvMiss:
    def __init__(self, mode, ignore):
        self.mode = mode
        self.ignore = ignore
        self._restore = []

    def hook(self):
        setitem, delitem, undo = MonkeyPatch.setitem, MonkeyPatch.delitem, MonkeyPatch.undo
        patcher = type(mock.patch.dict({}))
        enter, leave = patcher._patch_dict, patcher._unpatch_dict

        def patched_setitem(monkeypatch, dic, name, value):
            setitem(monkeypatch, dic, name, value)
            if dic is os.environ:
                recorder.change(_name(name))

        def patched_delitem(monkeypatch, dic, name, raising=True):
            delitem(monkeypatch, dic, name, raising)
            if dic is os.environ:
                recorder.change(_name(name))

        def patched_undo(monkeypatch):
            recorder.settle([_name(key) for dic, key, _ in monkeypatch._setitem
                             if dic is os.environ])
            undo(monkeypatch)

        def patched_enter(patch):
            before = dict(os.environ._data)
            enter(patch)
            if patch.in_dict is os.environ:
                after = os.environ._data
                touched = {os.environ.decodekey(k) for k in set(before) | set(after)
                           if before.get(k) != after.get(k)}
                for name in touched:
                    recorder.change(name)
                patch._envmiss = touched

        def patched_leave(patch):
            recorder.settle(getattr(patch, "_envmiss", ()))
            leave(patch)

        from multiprocessing.process import BaseProcess
        start = BaseProcess.start

        def patched_start(process):
            if recorder.in_test:
                recorder.changed.clear()
            start(process)

        for owner, name, new, old in (
                (BaseProcess, "start", patched_start, start),
                (MonkeyPatch, "setitem", patched_setitem, setitem),
                (MonkeyPatch, "delitem", patched_delitem, delitem),
                (MonkeyPatch, "undo", patched_undo, undo),
                (patcher, "_patch_dict", patched_enter, enter),
                (patcher, "_unpatch_dict", patched_leave, leave)):
            setattr(owner, name, new)
            self._restore.append((owner, name, old))

    def pytest_unconfigure(self):
        for owner, name, old in reversed(self._restore):
            setattr(owner, name, old)
        self._restore = []
        recorder.owned = False
        recorder.uninstall()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        recorder.drain()
        recorder.in_test = item.get_closest_marker("allow_unread_env") is None

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        report = outcome.get_result()
        if call.when == "setup" and report.passed:
            return  # fixtures have set things up; the test has yet to read them
        recorder.settle()
        found = [f for f in recorder.drain()
                 if not any(fnmatch.fnmatch(f[0], p) for p in self.ignore)]
        if call.when == "teardown":
            recorder.in_test = False
        if not found:
            return
        message = "\n".join(
            "%r was changed by this test but had no effect on %s:%d, which read it "
            "at import. Nothing read it again while it was changed" % f for f in found)
        if self.mode == "fail" and report.passed:
            report.outcome = "failed"
            report.longrepr = message
        elif self.mode == "warn":
            try:
                item.warn(EnvMissWarning(message))
            except EnvMissWarning:
                # -W error: fail this test. Raising here would abort the run.
                if report.passed:
                    report.outcome = "failed"
                    report.longrepr = message
                else:
                    report.sections.append(("envmiss", message))
        else:
            report.sections.append(("envmiss", message))
