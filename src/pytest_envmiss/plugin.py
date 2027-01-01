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

# A test can replace os.environ with a plain dict. Everything here means the real
# one, which is what holds the variables, so keep hold of it from the start.
_environ = os.environ
_environb = getattr(os, "environb", None)
_Environ = type(_environ)
# These methods call the same item operations as direct writes. Use exact
# frames so we don't mistake a write from a user helper for a test write.
_MAPPING_MUTATORS = tuple(getattr(getattr(_Environ, name), "__code__", None)
                          for name in ("pop", "popitem", "update", "setdefault",
                                       "__ior__"))  # __ior__ is |=
# Frames that only pass a read on: os.getenv/getenvb, Mapping.get and __contains__.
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
    return _environ.decodekey(_environ.encodekey(key))


def _value(name):
    """The current value, without counting as a read."""
    raw = _environ._data.get(_environ.encodekey(name))
    return None if raw is None else _environ.decodevalue(raw)


class Recorder:
    def __init__(self):
        self.root = None
        self.test_patterns = ["conftest.py"]
        self.at_import = {}     # name -> {(filename, line): (value read, module files)}
        self.redone = {}        # name -> module files run again since it was changed
        self.changed = {}       # name -> not read since the test changed it
        self.findings = {}
        self.start = {}         # the environment as this test found it
        self.track_direct = False
        self.cleared = set()    # removed by clear() and not put back yet
        self.clear_wrapper_code = None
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
            if environ is _environ and isinstance(key, str):
                recorder.read(_name(key), sys._getframe(1))
            elif environ is _environb and isinstance(key, bytes):
                # The POSIX views share storage. Use the text view's decoder
                # so byte keys, including non-UTF-8 names, match text writes.
                recorder.read(_environ.decodekey(key), sys._getframe(1))
            return original(environ, key)

        _Environ.__getitem__ = __getitem__

    def uninstall(self):
        if self._original is not None:
            _Environ.__getitem__ = self._original
            self._original = None
        self.in_test = False

    def read(self, name, frame):
        while frame is not None and (frame.f_code.co_filename in _PASS_THROUGH
                                     or frame.f_code is self.clear_wrapper_code):
            frame = frame.f_back
        if frame is None:
            return
        filename = frame.f_code.co_filename
        if filename.startswith(_TOOLS) or (not filename.startswith("<")
                                           and self._is_test_file(filename)):
            return
        self.changed.pop(name, None)
        # Was this read made while a module of yours was being imported?
        product, module = None, None
        while frame is not None:
            filename = frame.f_code.co_filename
            if self._is_product(filename):
                if product is None:
                    product = frame
                if frame.f_code.co_name == "<module>":
                    module = filename
                    break
            frame = frame.f_back
        if module is not None:
            where = (product.f_code.co_filename, product.f_lineno)
            sites = self.at_import.setdefault(name, {})
            modules = sites.get(where, (None, frozenset()))[1]
            sites[where] = (_value(name), modules | {module})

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
            self.redone.pop(name, None)

    def direct_change(self, name, before):
        after = _value(name)
        if before == after:
            return
        raw = self.start.get(_environ.encodekey(name))
        restored = after == (None if raw is None else _environ.decodevalue(raw))
        if name in self.cleared:
            self.cleared.discard(name)
            if restored:
                # clear() then put back: that is how tests restore os.environ.
                self.changed.pop(name, None)
                return
        if restored:
            # The old change may have been unread, but restoring it isn't
            # a fresh change. Use the value from before the successful write.
            self.settle_value(name, before)
        else:
            self.change(name)

    def settle_value(self, name, now):
        if not self.changed.pop(name, None):
            return
        redone = self.redone.get(name, set())
        for (filename, line), (then, modules) in self.at_import.get(name, {}).items():
            # A module run again has made its copies again, even if this time
            # it never got as far as reading the variable.
            if now != then and not modules <= redone:
                if self.root and filename.startswith(self.root + os.sep):
                    filename = filename[len(self.root) + 1:]
                self.findings[(name, filename, line)] = None

    def settle(self, names=None):
        """Judge changes that are about to be undone, or all of them."""
        for name in list(self.changed if names is None else names):
            if name in self.changed:
                self.settle_value(name, _value(name))

    def drain(self):
        found, self.findings, self.changed = list(self.findings), {}, {}
        self.redone = {}
        return found

    def audit(self):
        if self._audit_added:
            return
        self._audit_added = True

        def hook(event, args):
            if not (self.in_test and self.changed):
                return
            if event in _SPAWNS:
                self.changed.clear()
            elif event == "exec":  # a module body run by import or reload
                code = args[0]
                if getattr(code, "co_name", None) == "<module>":
                    # a copy: another thread may import at the same moment
                    for name in list(self.changed):
                        self.redone.setdefault(name, set()).add(code.co_filename)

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

        def watch_direct(write):
            def wrapped(environ, key, *args):
                if (recorder.track_direct and environ is _environ
                        and isinstance(key, str)):
                    caller = sys._getframe(1)
                    while caller and caller.f_code in _MAPPING_MUTATORS:
                        caller = caller.f_back
                    if caller and recorder._is_test_file(caller.f_code.co_filename):
                        name = _name(key)
                        before = _value(name)
                        result = write(environ, key, *args)
                        recorder.direct_change(name, before)
                        return result
                return write(environ, key, *args)
            return wrapped

        clear = _Environ.clear

        def patched_clear(environ, *args, **kwargs):
            if (not recorder.track_direct or environ is not _environ
                    or not recorder._is_test_file(sys._getframe(1).f_code.co_filename)):
                return clear(environ, *args, **kwargs)
            # Some Python versions clear the backing store directly, without
            # going through __delitem__. Judge only keys actually removed.
            before = dict(environ._data)
            try:
                return clear(environ, *args, **kwargs)
            finally:
                for key in before.keys() - environ._data.keys():
                    name = environ.decodekey(key)
                    previous = environ.decodevalue(before[key])
                    # Judge the unread value clear() actually took away. A
                    # failed clear must not settle a value still in use.
                    recorder.settle_value(name, previous)
                    recorder.direct_change(name, previous)
                    recorder.cleared.add(name)

        recorder.clear_wrapper_code = patched_clear.__code__

        def patched_setitem(monkeypatch, dic, name, value):
            setitem(monkeypatch, dic, name, value)
            if dic is _environ:
                recorder.change(_name(name))

        def patched_delitem(monkeypatch, dic, name, raising=True):
            delitem(monkeypatch, dic, name, raising)
            if dic is _environ:
                recorder.change(_name(name))

        def patched_undo(monkeypatch):
            recorder.settle([_name(key) for dic, key, _ in monkeypatch._setitem
                             if dic is _environ])
            undo(monkeypatch)

        def patched_enter(patch):
            before = dict(_environ._data)
            enter(patch)
            if patch.in_dict is _environ:
                after = _environ._data
                touched = {_environ.decodekey(k) for k in set(before) | set(after)
                           if before.get(k) != after.get(k)}
                for name in touched:
                    recorder.change(name)
                patch._envmiss = touched

        def patched_leave(patch):
            names = set(getattr(patch, "_envmiss", ()))
            if patch.in_dict is _environ:
                # Leaving also undoes anything written inside the block.
                names.update(n for n in recorder.changed
                             if _value(n) != patch._original.get(n))
            recorder.settle(names)
            leave(patch)

        from multiprocessing.process import BaseProcess
        start = BaseProcess.start

        def patched_start(process):
            if recorder.in_test:
                recorder.changed.clear()
            start(process)

        for name in ("__setitem__", "__delitem__"):
            old = getattr(_Environ, name)
            setattr(_Environ, name, watch_direct(old))
            self._restore.append((_Environ, name, old))

        for owner, name, new, old in (
                (_Environ, "clear", patched_clear, vars(_Environ).get("clear")),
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
            if old is None:
                delattr(owner, name)  # restore inherited os.environ.clear
            else:
                setattr(owner, name, old)
        self._restore = []
        recorder.clear_wrapper_code = None
        recorder.owned = False
        recorder.track_direct = False
        recorder.uninstall()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        recorder.drain()
        recorder.start = dict(_environ._data)
        recorder.cleared.clear()
        recorder.in_test = item.get_closest_marker("allow_unread_env") is None
        recorder.track_direct = recorder.in_test

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope == "function" or not recorder.track_direct:
            yield
            return
        # A wider fixture's writes serve many tests, not only the first one.
        before = dict(_environ._data)
        recorder.track_direct = False
        try:
            yield
        finally:
            recorder.track_direct = True
        after = _environ._data
        for key in before.keys() | after.keys():
            if before.get(key) != after.get(key):
                if key in after:
                    recorder.start[key] = after[key]
                else:
                    recorder.start.pop(key, None)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item):
        # Direct writes now are usually fixture cleanup, possibly for a
        # fixture set up by a previous test. Don't count them as new changes.
        recorder.track_direct = False
        yield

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
