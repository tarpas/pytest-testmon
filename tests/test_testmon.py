import importlib.util
import os
import platform

import datetime
from typing import Callable

import sys
import textwrap
import time
import pytest

from testmon import db
from testmon.process_code import (
    Module,
    create_fingerprint_source,
    create_fingerprint,
    noncached_get_files_shas,
    read_source_sha,
)
from testmon.testmon_core import (
    eval_environment,
    TestmonData,
)
from testmon.process_code import blob_to_checksums

from testmon.testmon_core import TestmonCollector as CoreTestmon
from testmon.testmon_core import TestmonData as CoreTestmonData
from tests.coveragepy import coveragetest
from tests.test_core import CoreTestmonDataForTest, git_repo  # noqa: F401


from threading import Thread, Condition

from tests.lib4tests import GetTestmonDataPlugin, LocalRemote  # noqa: F401

# use the fixture here

from testmon.common import drop_patch_version, get_system_packages

pytest_plugins = ("pytester",)


def two_lines_function():
    a = 1
    return a + 1


def track_it(testdir, func):
    testmon = CoreTestmon(rootdir=testdir.tmpdir.strpath, testmon_labels=set())
    with CoreTestmonData.for_local_run("") as testmon_data:
        #    testmon.setup_coverage()
        testmon.start_testmon("test_a.py::test_1")
        func()
        nodes_files_lines = testmon.get_batch_coverage_data()
        testmon.close()

        files_fingerprints = {}
        for filename, lines in nodes_files_lines["test_a.py::test_1"].items():
            module = testmon_data.source_tree.get_file(filename)
            if module:
                fingerprint = create_fingerprint(module, lines)
                files_fingerprints[filename] = fingerprint

        return files_fingerprints


@pytest.fixture
def test_a(testdir):
    return testdir.makepyfile(
        test_a="""\
                def test_1():
                    print(1)
    """
    )


def changepyfile(testdir, *args, **kwargs):
    f = testdir.makepyfile(*args, **kwargs)
    f.setmtime(1)
    return f


def write_source_code_to_a_file(file_handle, source_code):
    file_handle.write_text(textwrap.dedent(source_code), "utf-8")
    return file_handle


@pytest.fixture
def local_remote(request, testdir) -> LocalRemote:
    """Parametrized in tests/conftest.py over the registered flavours; the param is the factory."""
    lr = request.param(testdir)
    yield lr
    lr.close()


class TestCoreTestmon:
    def test_start_stop(self):
        testmon = CoreTestmon("")
        testmon.start_testmon("1")
        testmon2 = CoreTestmon("")
        testmon2.start_testmon("2")
        testmon3 = CoreTestmon("")
        testmon3.close()
        testmon2.start_testmon("4")
        two_lines_function()
        testmon2.close()
        testmon.close()


class TestFundamental:
    def test_changed_constants_module(self, testdir):
        testdir.makepyfile(
            consts="""
            A = 1
        """
        )
        testdir.makepyfile(
            test_a="""
            import consts
            def test_add():
                assert consts.A == 1
        """
        )
        testdir.runpytest_inprocess("--testmon")
        changepyfile(
            testdir,
            consts="""
            A = 2
        """,
        )
        result = testdir.runpytest_inprocess("--testmon")
        result.reprec.assertoutcome(failed=1)


PKG_TYPES = """
    from typing import NamedTuple

    class Entry(NamedTuple):
        identifier: int
"""


class TestImportDependencies:
    """A test depends on the module-level code of the modules imported by the
    files it executed, also when it executes no line there."""

    @pytest.fixture
    def package(self, local_remote):
        local_remote.makepyfile(
            **{
                "pkg/__init__": """
                    from .types import Entry
                    from .other import LIMIT
                """,
                "pkg/types": PKG_TYPES,
                "pkg/other": """
                    LIMIT = 1

                    def helper():
                        return 1
                """,
                "pkg/callbacks": """
                    from pkg import Entry

                    def make():
                        return Entry(1)
                """,
                "test_a": """
                    from pkg.callbacks import make

                    def test_entry():
                        assert make() == (1,)
                """,
            }
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)
        return local_remote

    def test_generated_method_through_reexport(self, package):
        changepyfile(
            package.testdir,
            **{"pkg/types": PKG_TYPES + "        flag: bool = False\n"},
        )
        result = package.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)

    def test_function_local_import_does_not_hide_reexport(self, local_remote):
        local_remote.makepyfile(
            provider="VALUE = 1",
            other="VALUE = 10",
            facade="""
                from provider import VALUE
                def unrelated():
                    from other import VALUE
                    return VALUE
            """,
            test_value="from facade import VALUE\ndef test_read(): assert VALUE == 1",
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)
        changepyfile(local_remote.testdir, provider="VALUE = 222")
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(failed=1)

    @pytest.mark.parametrize(
        "old_suffix",
        ["", ";fingerprint=1,imports=0"],
        ids=["unversioned", "imports-off"],
    )
    def test_results_without_import_dependencies_are_not_reused(
        self, local_remote, old_suffix
    ):
        test_file = "test_value.py"
        local_remote.makepyfile(
            provider="VALUE = 1",
            test_value="from provider import VALUE\ndef test_read(): assert VALUE == 1",
        )
        # Both older formats could record a pass with only the test file.
        proxy = local_remote.open_db() if local_remote.open_db else None
        with TestmonData(str(local_remote.tmpdir), database=proxy) as old:
            execution = old.db.initiate_execution(
                "default",
                drop_patch_version(get_system_packages()) + old_suffix,
                platform.python_version(),
                {},
            )["exec_id"]
            module = old.source_tree.get_file(test_file)
            dependency = {
                "filename": test_file,
                "fsha": module.fs_fsha,
                "mtime": module.mtime,
                "method_checksums": create_fingerprint(module, {1, 2}),
            }
            old.db.insert_test_file_fps(
                {
                    test_file + "::test_read": {
                        "deps": [dependency],
                        "duration": 0.1,
                        "failed": False,
                    }
                },
                execution,
            )
            old.db.finish_execution(execution)
        changepyfile(local_remote.testdir, provider="VALUE = 222")
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(failed=1)

    def test_function_body_of_imported_module(self, package):
        changepyfile(
            package.testdir,
            **{
                "pkg/types": PKG_TYPES
                + "\n        def text(self):\n            return 'a'\n"
            },
        )
        package.runpytest_inprocess("--testmon").assert_outcomes(passed=1)
        changepyfile(
            package.testdir,
            **{
                "pkg/types": PKG_TYPES
                + "\n        def text(self):\n            return 'b'\n"
            },
        )
        result = package.runpytest_inprocess("--testmon")
        result.assert_outcomes()

    def test_module_not_named_by_the_import(self, package):
        changepyfile(
            package.testdir,
            **{
                "pkg/other": """
                    LIMIT = 2

                    def helper():
                        return 1
                """
            },
        )
        result = package.runpytest_inprocess("--testmon")
        result.assert_outcomes()

    def test_dataclass_default(self, local_remote):
        source = """
            from dataclasses import dataclass

            @dataclass
            class Config:
                retries: int = {}
        """
        local_remote.makepyfile(
            settings=source.format(1),
            test_a="""
                from settings import Config

                def test_retries():
                    assert Config().retries == 1
            """,
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)
        changepyfile(local_remote.testdir, settings=source.format(2))
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)

    def test_relative_and_star_imports(self, local_remote):
        local_remote.makepyfile(
            **{
                "app/__init__": "",
                "app/consts": "A = 1\n",
                "app/api": "from .consts import *\n",
                "app/tests/__init__": "",
                "app/tests/test_a": """
                    from ..api import A

                    def test_a():
                        assert A == 1
                """,
            }
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)
        changepyfile(local_remote.testdir, **{"app/consts": "A = 2\n"})
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)


class TestNameBlocks:
    """A module-level name is a block of its own. Its change runs the tests that read
    the name, in any module, and no other test."""

    PROJECT = {
        "consts": "LIMIT = 5\nUNUSED = 1\n",
        "lib": """
            from consts import LIMIT

            def limit():
                return LIMIT

            def other():
                return 1
        """,
        "test_a": """
            from lib import limit, other

            def test_limit():
                assert limit() == 5

            def test_other():
                assert other() == 1
        """,
    }

    def changed(self, local_remote, before, after, first=None):
        """The result of the run after the change of some files of the project."""
        local_remote.makepyfile(**before)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(**(first or {"passed": 2}))
        changepyfile(local_remote.testdir, **after)
        return local_remote.runpytest_inprocess("--testmon")

    @pytest.mark.parametrize(
        "consts, outcomes",
        [
            ("LIMIT = 6\nUNUSED = 1\n", {"failed": 1}),
            ("LIMIT = 5\nUNUSED = 2\n", {}),
            ("LIMIT = 5\nUNUSED = 1\nADDED = 3\n", {}),
            ("UNUSED = 1\n", {"errors": 1}),
        ],
        ids=["changed", "another changed", "added", "removed"],
    )
    def test_constant_read_by_an_executed_function(
        self, local_remote, consts, outcomes
    ):
        result = self.changed(local_remote, self.PROJECT, {"consts": consts})
        result.assert_outcomes(**outcomes)

    @pytest.mark.parametrize(
        "lib",
        [
            "import consts\n\ndef limit():\n    return consts.LIMIT\n",
            "def limit():\n    from consts import LIMIT\n    return LIMIT\n",
            "def limit():\n    import consts\n    return consts.LIMIT\n",
            "from consts import *\n\ndef limit():\n    return LIMIT\n",
        ],
        ids=["attribute", "local import", "local attribute", "star"],
    )
    def test_ways_to_read_a_name_of_another_module(self, local_remote, lib):
        project = {
            "consts": self.PROJECT["consts"],
            "lib": lib + "\ndef other():\n    return 1\n",
            "test_a": self.PROJECT["test_a"],
        }
        result = self.changed(
            local_remote, project, {"consts": "LIMIT = 6\nUNUSED = 1\n"}
        )
        result.assert_outcomes(failed=1)

    def test_value_computed_from_a_name_of_another_module(self, local_remote):
        project = {
            "base": "BASE = 5\nOTHER = 1\n",
            "derived": "from base import BASE\nVALUE = BASE * 2\n",
            "test_a": """
                from derived import VALUE

                def test_value():
                    assert VALUE == 10

                def test_other():
                    pass
            """,
        }
        result = self.changed(local_remote, project, {"base": "BASE = 6\nOTHER = 1\n"})
        result.assert_outcomes(failed=1)

    def test_class_attribute_inherited_from_another_module(self, local_remote):
        project = {
            "base": "class Base:\n    kind = 'a'\n",
            "child": "from base import Base\n\nclass Child(Base):\n    pass\n",
            "test_a": """
                from child import Child

                def test_kind():
                    assert Child.kind == 'a'
            """,
            "test_b": "def test_unrelated():\n    pass\n",
        }
        result = self.changed(
            local_remote, project, {"base": "class Base:\n    kind = 'b'\n"}
        )
        result.assert_outcomes(failed=1)

    def test_name_that_global_code_reads_concerns_the_tests_of_the_module(
        self, local_remote
    ):
        project = dict(self.PROJECT)
        project["lib"] = textwrap.dedent(project["lib"]) + (
            "\nclass Config:\n    limit = LIMIT\n"
        )
        result = self.changed(
            local_remote, project, {"consts": "LIMIT = 6\nUNUSED = 1\n"}
        )
        result.assert_outcomes(failed=1, passed=1)

    def test_added_import_runs_the_tests_of_its_file(self, local_remote):
        """A test depends on all module-level code of a file in which it executed a
        line, as it did before name blocks."""
        test_a = textwrap.dedent(self.PROJECT["test_a"])
        added = "import os\n" + test_a + "\ndef test_new():\n    assert not os.sep\n"
        result = self.changed(local_remote, self.PROJECT, {"test_a": added})
        result.assert_outcomes(failed=1, passed=2)

    @pytest.mark.parametrize(
        "values, changed",
        [
            (
                "LIMIT = 1\nVALUE = LIMIT\nLIMIT = 2\n\ndef get():\n    return VALUE\n",
                "LIMIT = 1\nLIMIT = 2\nVALUE = LIMIT\n\ndef get():\n    return VALUE\n",
            ),
            (
                "VALUE = 1\n\ndef get():\n    return globals()['VALUE']\n",
                "VALUE = 2\n\ndef get():\n    return globals()['VALUE']\n",
            ),
            (
                "state = []\n_done = state.append(1)\n\ndef get():\n    return len(state)\n",
                "state = []\n_done = state.extend('ab')\n\ndef get():\n    return len(state)\n",
            ),
        ],
        ids=[
            "order of assignments",
            "name read by a string",
            "effect in an assignment",
        ],
    )
    def test_module_level_code_of_an_executed_file(self, local_remote, values, changed):
        """What no name tells: the test executed a line in the file, so it runs."""
        test_read = (
            "from values import get\n\ndef test_read():\n    assert get() == 1\n"
        )
        project = {"values": values, "test_read": test_read}
        result = self.changed(local_remote, project, {"values": changed}, {"passed": 1})
        result.assert_outcomes(failed=1)

    def test_module_imported_from_a_module_that_imports_it(self, local_remote):
        """`config` is `pkg.values`, by the import in `facade`."""
        project = {
            "facade": "from pkg import values as config\n",
            "pkg/__init__": "",
            "pkg/values": "LIMIT = 1\n",
            "test_read": """
                from facade import config

                def test_read():
                    assert config.LIMIT == 1
            """,
        }
        result = self.changed(
            local_remote, project, {"pkg/values": "LIMIT = 200\n"}, {"passed": 1}
        )
        result.assert_outcomes(failed=1)

    def test_name_that_a_later_star_import_starts_to_bring(self, local_remote):
        """It stands for the name that the test read from the earlier star import."""
        project = {
            "defaults": "LIMIT = 1\n",
            "overrides": "OTHER = 2\n",
            "test_read": """
                from defaults import *
                from overrides import *

                def test_read():
                    assert LIMIT == 1
            """,
        }
        result = self.changed(
            local_remote,
            project,
            {"overrides": "OTHER = 2\nLIMIT = 3\n"},
            {"passed": 1},
        )
        result.assert_outcomes(failed=1)

    def test_annotation_that_replaces_the_binding(self, local_remote):
        """`LIMIT: int` binds nothing, so the import of the name fails."""
        project = {
            "values": "LIMIT = 1\n",
            "test_read": "from values import LIMIT\n\ndef test_read():\n    pass\n",
        }
        result = self.changed(
            local_remote, project, {"values": "LIMIT: int\n"}, {"passed": 1}
        )
        result.assert_outcomes(errors=1)

    @pytest.mark.xfail(
        strict=True,
        reason="the block of VALUE does not tell which assignment to LIMIT it read",
    )
    def test_assignment_moved_past_another_one(self, local_remote):
        """In a module where the test executed no line."""
        project = {
            "values": "LIMIT = 1\nVALUE = LIMIT\nLIMIT = 2\n",
            "test_read": "from values import VALUE\n\ndef test_read():\n    assert VALUE == 1\n",
        }
        result = self.changed(
            local_remote,
            project,
            {"values": "LIMIT = 1\nLIMIT = 2\nVALUE = LIMIT\n"},
            {"passed": 1},
        )
        result.assert_outcomes(failed=1)

    @pytest.mark.xfail(
        strict=True,
        reason="an attribute read on a parameter is not followed to the module passed in",
    )
    def test_module_passed_to_a_function(self, local_remote):
        project = {
            "values": "LIMIT = 1\n",
            "test_read": """
                import values

                def get_limit(module):
                    return module.LIMIT

                def test_read():
                    assert get_limit(values) == 1
            """,
        }
        result = self.changed(
            local_remote, project, {"values": "LIMIT = 200\n"}, {"passed": 1}
        )
        result.assert_outcomes(failed=1)

    def test_variable_that_pytest_reads(self, local_remote):
        test_a = """
            import pytest

            pytestmark = pytest.mark.skipif(False, reason="")

            def test_one():
                pass

            def test_two():
                assert pytest
        """
        result = self.changed(
            local_remote,
            {"test_a": test_a},
            {"test_a": test_a.replace("skipif(False", "skipif(True")},
        )
        result.assert_outcomes(skipped=2)

    def test_function_registered_by_its_decorator(self, local_remote):
        """Adding one concerns the tests that import the module, not only those that
        execute a function of it."""
        handlers = (
            "from registry import register\n\n@register\ndef one():\n    return 1\n"
        )
        project = {
            "registry": """
                HANDLERS = []

                def register(function):
                    HANDLERS.append(function)
                    return function
            """,
            "handlers": handlers,
            "test_a": """
                import handlers
                from registry import HANDLERS

                def test_count():
                    assert len(HANDLERS) == 1

                def test_run():
                    assert handlers.one() == 1
            """,
            "test_b": "def test_unrelated():\n    pass\n",
        }
        added = handlers + "\n@register\ndef two():\n    return 2\n"
        result = self.changed(
            local_remote, project, {"handlers": added}, first={"passed": 3}
        )
        result.assert_outcomes(failed=1, passed=1)

    def test_removed_function_that_is_still_imported(self, local_remote):
        """The import of a removed function fails, also for a test that never
        called it."""
        used = "def used():\n    return 1\n"
        project = {
            "impl": used + "\ndef unused():\n    return 2\n",
            "test_value": """
                from impl import used, unused

                def test_read():
                    assert used() == 1
            """,
        }
        result = self.changed(local_remote, project, {"impl": used}, {"passed": 1})
        result.assert_outcomes(errors=1)

    @pytest.mark.parametrize(
        "impl, outcomes",
        [
            ("USED = 1\n", {"errors": 1}),
            ("USED = 1\nLIMIT = 3\n", {}),
        ],
        ids=["removed", "changed"],
    )
    def test_name_that_only_another_function_reads(self, local_remote, impl, outcomes):
        """The import of a name runs for every test of the module: it needs the name
        to be there, and its value only where the name is read. The test executes
        no line of `impl`."""
        project = {
            "impl": "USED = 1\nLIMIT = 2\n",
            "lib": """
                from impl import USED, LIMIT

                def first():
                    return USED

                def second():
                    return LIMIT
            """,
            "test_value": """
                from lib import first

                def test_read():
                    assert first() == 1
            """,
        }
        result = self.changed(local_remote, project, {"impl": impl}, {"passed": 1})
        result.assert_outcomes(**outcomes)

    def test_first_code_in_an_empty_module(self, local_remote):
        """A file without statements has a global block too: its first code runs
        the tests that import it."""
        project = {
            "pkg/__init__": "",
            "pkg/impl": "value = 1\n",
            "test_value": """
                from pkg.impl import value
                import pkg

                def test_read():
                    assert value == 1 and pkg
            """,
        }
        result = self.changed(
            local_remote,
            project,
            {"pkg/__init__": "from .impl import valu\n"},
            {"passed": 1},
        )
        result.assert_outcomes(errors=1)


class TestPytestReportHeader:
    def test_nocollect(self, testdir, test_a):
        result = testdir.runpytest_inprocess("--testmon-nocollect")
        result.stdout.fnmatch_lines(
            [
                "*testmon: collection deactivated*",
            ]
        )

    def test_help(self, testdir, test_a):
        result = testdir.runpytest_inprocess("--testmon", "--help")
        assert result.ret == 0

    def test_select(self, testdir, test_a):
        result = testdir.runpytest_inprocess("--testmon-noselect")
        result.stdout.fnmatch_lines(
            [
                "*testmon: selection deactivated*",
            ]
        )

    def test_survey_notification(self, local_remote):
        match_string = (
            "Help shape testmon! Tell us what saves you time "
            "and what we can improve: https://testmon.org/survey"
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines([match_string])

        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.no_fnmatch_line(match_string)

        tmdata = local_remote.td

        tmdata.db.write_attribute(
            "last_survey_notification_date",
            str(datetime.date.today() - datetime.timedelta(days=30)),
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines([match_string])
        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.no_fnmatch_line(match_string)

    def test_no(self, testdir, test_a):
        pass
        result = testdir.runpytest_inprocess("--no-testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: deactivated through --no-testmon*",
            ]
        )

    @pytest.mark.xfail(
        strict=True,
        reason="an enclosing `coverage run` is not detected; testmon starts collecting anyway",
    )
    def test_deactivated_bc_coverage(self, testdir, test_a):
        result = testdir.run("coverage", "run", "-m", "pytest", "--testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: collection automatically deactivated "
                "because coverage.py was detected and simultaneous collection is not supported*"
            ]
        )

    def test_active_newdb(self, testdir, test_a):
        result = testdir.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: new DB, environment: default",
            ]
        )

    def test_active_deselect(self, testdir, test_a):
        testdir.runpytest_inprocess("--testmon")
        result = testdir.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: changed files: 0, unchanged files: 1*",
            ]
        )

    def test_nocollect_deselect(self, testdir, test_a):
        testdir.runpytest_inprocess("--testmon")
        result = testdir.runpytest_inprocess("--testmon-nocollect")
        result.stdout.fnmatch_lines(["*testmon: collection deactivated*"])


FINGERPRINTPRINT = create_fingerprint_source("print(1)", {1})


class TestVariant:
    def test_separation(self, testdir):
        with CoreTestmonDataForTest(environment="1") as td1:
            td1.write_fixture("test_a.py::test_1", {"test_a.py": FINGERPRINTPRINT})

            with CoreTestmonDataForTest(environment="2") as td2:
                td2.write_fixture("test_a.py::test_2", {"test_a.py": FINGERPRINTPRINT})

                with CoreTestmonData.for_local_run("", environment="2") as td3:
                    assert set(td3.all_tests) == {"test_a.py::test_2"}

    def test_header(self, testdir):
        testdir.makeini(
            """
                        [pytest]
                        environment_expression='1'
                        """
        )
        result = testdir.runpytest_inprocess("-v", "--testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: new DB, environment: 1*",
            ]
        )

    def test_header_nonstr(self, testdir):
        testdir.makeini(
            """
                        [pytest]
                        environment_expression=int(1)
                        """
        )
        result = testdir.runpytest_inprocess("-v", "--testmon")
        result.stdout.fnmatch_lines(
            [
                "*testmon: new DB, environment: 1*",
            ]
        )

    def test_empty(self, testdir):
        config = testdir.parseconfigure()
        assert eval_environment(config.getini("environment_expression")) == ""

    def test_environment_md5(self, testdir, monkeypatch):
        testdir.makeini(
            """
                        [pytest]
                        environment_expression=md5('TEST')
                        """
        )
        config = testdir.parseconfigure()
        assert (
            eval_environment(config.getini("environment_expression"))
            == "033bd94b1168d7e4f0d644c3c95e35bf"
        )

    def test_env(self, testdir, monkeypatch):
        monkeypatch.setenv("TEST_V", "JUST_A_TEST")
        testdir.makeini(
            """
                        [pytest]
                        environment_expression=os.environ.get('TEST_V')
                        """
        )
        config = testdir.parseconfigure()
        assert (
            eval_environment(config.getini("environment_expression")) == "JUST_A_TEST"
        )

    def test_nonsense(self, testdir):
        testdir.makeini(
            """
                        [pytest]
                        environment_expression=nonsense
                        """
        )
        config = testdir.parseconfigure()
        assert "NameError" in eval_environment(config.getini("environment_expression"))

    # Test that ``os`` is available in list comprehensions.
    def test_complex(self, testdir, monkeypatch):
        monkeypatch.setenv("TEST_V", "JUST_A_TEST")
        testdir.makeini(
            """
            [pytest]
            environment_expression="_".join([x + ":" + os.environ[x] for x in os.environ if x == 'TEST_V'])
            """  # noqa: E501
        )
        config = testdir.parseconfigure()
        assert (
            eval_environment(config.getini("environment_expression"))
            == "TEST_V:JUST_A_TEST"
        )


class CodeSample:
    def __init__(self, source_code, expected_coverage=None, possible_lines=None):
        self.source_code = source_code
        self.expected_coverage = expected_coverage or {}
        self.possible_lines = possible_lines or []


class TestmonDeselect(object):
    def test_dont_readcoveragerc(self, local_remote):
        p = local_remote.tmpdir.join(".coveragerc")
        p.write("[")
        local_remote.makepyfile(
            test_a="""
            def test_add():
                pass
        """
        )
        local_remote.runpytest_inprocess("--testmon")

    def test_simple_change(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 == 3
                    """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)

        test_a = local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 + 3 == 6
                    """
        )
        test_a.setmtime(1424880935)

        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*passed*",
            ]
        )

    def test_status_code_tests_deselected(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 == 1
                    """
        )

        # running testmon with one passed test
        local_remote.runpytest_inprocess("--testmon")

        # running testmon with one deselected test
        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0

    def test_simple_change_1_of_2(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 == 3

            def test_2():
                assert True
                    """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=2)

        test_a = local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 + 3 == 6

            def test_2():
                assert True

                    """
        )
        test_a.setmtime(1424880935)

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            passed=1, deselected=0 if local_remote.name == "xdist" else 1
        )

    def test_re_executing_failed(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            import os

            def test_file(): # test that on first run fails, but on second one passes
                if os.path.exists('check'): # if file exists then pass the test
                    assert True
                else: # otherwise create the file and fail the test
                    open('check', 'a').close()
                    assert False
                    """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)

    def test_simple_change_1_of_2_with_decorator(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            import pytest

            @pytest.mark.skipif('False')
            def test_add():
                assert 1 + 2 == 3

            def test_2():
                assert True
                    """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=2)

        time.sleep(0.1)
        local_remote.makepyfile(
            test_a="""
            import pytest

            @pytest.mark.skipif('False')
            def test_add():
                assert 1 + 2 + 3 == 6

            def test_2():
                assert True
                    """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            passed=1, deselected=0 if local_remote.name == "xdist" else 1
        )

    def test_not_running_after_failure(self, local_remote):
        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                pass
        """,
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(1, 0, 0)

        sys.modules.pop("test_a", None)

        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                1/0
        """,
        )
        tf.setmtime(1424880936)
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(0, 0, 1)
        sys.modules.pop("test_a", None)

        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                blas
        """,
        )
        tf.setmtime(1424880937)
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(0, 0, 1)

        sys.modules.pop("test_a", None)

        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                pass
                pass
        """,
        )
        tf.setmtime(1424880938)
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(1, 0, 0)
        sys.modules.pop("test_a", None)

    def test_fantom_failure(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_add():
                1/0
        """,
        )
        local_remote.runpytest_inprocess("--testmon", "-v")

        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                pass
        """,
        )
        tf.setmtime(1)
        local_remote.runpytest_inprocess("--testmon", "-v")

        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(0, 0, 0)

    def test_rerun_failures(self, local_remote):
        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                1/0
        """,
            test_b="""
            def test_add():
                assert 1==1
        """,
        )
        local_remote.runpytest_inprocess("--testmon", "-v")

        tf = local_remote.makepyfile(
            test_b="""
            def test_add():
                assert 2==2
        """,
        )
        tf.setmtime(1)
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(1, 0, 1)

    def test_skipped(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            import pytest
            @pytest.mark.skip
            def test_add():
                1/0
        """,
        )
        local_remote.runpytest_inprocess("--testmon", "-v")
        testmon_data = local_remote.td
        assert "test_a.py::test_add" in testmon_data.all_tests

    def test_skipped_starting_line2(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            #line not in AST
            import pytest
            @pytest.mark.skip
            def test_add():
                1/0
        """,
        )
        local_remote.runpytest_inprocess("--testmon", "-v")
        assert "test_a.py::test_add" in local_remote.td.all_tests

    @pytest.mark.xfail(
        strict=True,
        reason="a skipped test executes nothing, so no file is recorded for it in all_files",
    )
    def test_skipped_under_dir(self, local_remote):
        subdir = local_remote.testdir.mkdir("tests")

        tf = subdir.join("test_a.py")
        tf.write(
            textwrap.dedent(
                """
            import pytest
            @pytest.mark.skip
            def test_add():
                1/0
        """,
            )
        )
        tf.setmtime(1)
        local_remote.runpytest_inprocess("--testmon", "-v", "tests")

        testmon_data = local_remote.td

        assert "tests/test_a.py" + "::test_add" in testmon_data.all_tests
        assert "tests/test_a.py" in testmon_data.all_files

    def test_wrong_result_processing(self, local_remote):
        def assert_test_failed(test_name, testmon_data):
            result = testmon_data.all_tests[test_name]["failed"]
            return result

        tf = local_remote.makepyfile(
            test_a="""
            def test_add():
                1/0
        """,
        )

        configs = []

        local_remote.runpytest_inprocess(
            "--testmon",
            "-v",
        )

        assert assert_test_failed("test_a.py::test_add", local_remote.td)

        tf = local_remote.makepyfile(
            test_a="""
            import pytest
            @pytest.mark.skip
            def test_add():
                1/0/0
        """,
        )
        tf.setmtime(1)
        local_remote.runpytest_inprocess(
            "--testmon",
            "-v",
        )

        assert assert_test_failed("test_a.py::test_add", local_remote.td) == False

        tf = local_remote.makepyfile(
            test_a="""
            import pytest
            def test_add():
                1/0
        """,
        )
        tf.setmtime(2)
        local_remote.runpytest_inprocess(
            "--testmon",
            "-v",
        )

        assert assert_test_failed("test_a.py::test_add", local_remote.td)

    def test_lf(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_add():
                1/0
        """,
        )
        testdir.runpytest_inprocess("--testmon", "-v", "-p", "no:assertion")

        result = testdir.runpytest_inprocess("--testmon", "-v", "-p", "no:assertion")
        result.assert_outcomes(failed=1, passed=0)

        result = testdir.runpytest_inprocess(
            "--testmon", "-v", "--lf", "-p", "no:assertion"
        )
        result.stdout.fnmatch_lines(
            [
                "*selection automatically deactivated because --lf was used*",
            ]
        )
        result.assert_outcomes(failed=1, passed=0)

    def test_easy(self, local_remote):
        expected_paths = {"source/a.py", "testing/test_a.py"}

        tests_subdir_path = local_remote.mkpydir("testing")
        source_subdir_path = local_remote.mkpydir("source")
        testfile = tests_subdir_path / "test_a.py"
        testfile.write_text(
            """from source.a import add
def test_add():    assert add(1, 2) == 3
            """,
            encoding="utf-8",
        )
        sourcefile = source_subdir_path / "a.py"
        sourcefile.write_text(
            """def add(a, b):    return a + b
            """,
            encoding="utf-8",
        )
        result = local_remote.runpytest_inprocess("--testmon", "--tb=long", "-v")
        result.stdout.re_match_lines(
            [
                ".*(test_a.py::test_add PASSED|PASSED testing/test_a.py::test_add).*",
            ]
        )
        testmon_data = local_remote.td

        testmon_data.determine_stable()
        assert not bool(testmon_data.system_packages_change)

    def test_partial_run_keeps_affected_tests_of_other_files(self, local_remote):
        source = local_remote.mkpydir("source")
        a = write_source_code_to_a_file(source / "a.py", "def value():\n    return 1\n")
        write_source_code_to_a_file(source / "b.py", "def other():\n    return 1\n")
        write_source_code_to_a_file(
            local_remote.mkpydir("tx") / "test_x.py",
            """
            from source import a
            def test_x():
                assert a.value()
            """,
        )
        write_source_code_to_a_file(
            local_remote.mkpydir("ty") / "test_y.py",
            """
            from source import a, b
            def test_uses_a():
                assert a.value()
            def test_uses_b():
                assert b.other()
            """,
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(["*3 passed*"])

        write_source_code_to_a_file(a, "def value():\n    return 2\n")
        a.setmtime(1424880935)
        # test_uses_a is affected too, but only tx is run: its file is not collected.
        result = local_remote.runpytest_inprocess("--testmon", "tx")
        result.stdout.fnmatch_lines(["*1 passed*"])

        # Forgetting test_uses_a there would leave ty/test_y.py with its stable test alone,
        # so the file would be skipped at collection and test_uses_a would never run again.
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.stdout.re_match_lines(
            [".*(test_y.py::test_uses_a PASSED|PASSED ty/test_y.py::test_uses_a).*"]
        )
        result.stdout.fnmatch_lines(["*1 passed*"])
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)

    def test_packages_hit(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_add():
                assert True
        """
        )
        testdir.runpytest_inprocess("--testmon")

        with CoreTestmonData.for_local_run("") as tmdata_with_dummy_packages:
            tmdata_with_dummy_packages.determine_stable()
            assert bool(not tmdata_with_dummy_packages.system_packages_change)

    def test_packages_miss(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_add():
                assert True
        """
        )
        testdir.runpytest_inprocess("--testmon")

        with CoreTestmonData.for_local_run(
            "", system_packages="nonsense"
        ) as tmdata_with_dummy_packages:
            tmdata_with_dummy_packages.determine_stable()
            assert bool(tmdata_with_dummy_packages.system_packages_change)

    def test_maxfail_updates_cached_passes(self, testdir, monkeypatch):
        testdir.makepyfile(
            """
            import os
            import pytest

            @pytest.mark.parametrize("n", [0, 1, 2])
            def test_case(n):
                assert not os.getenv("TESTMON_FAIL_CASE")
            """
        )
        monkeypatch.delenv("TESTMON_FAIL_CASE", raising=False)
        testdir.runpytest_inprocess("--testmon").assert_outcomes(passed=3)

        # Fail whichever case runs first, without changing any source files.
        monkeypatch.setenv("TESTMON_FAIL_CASE", "1")
        testdir.runpytest_inprocess("--testmon-noselect", "-x").assert_outcomes(
            failed=1
        )
        testdir.runpytest_inprocess("--testmon").assert_outcomes(failed=1, deselected=2)

    def test_maxfail_during_teardown_saves_completed_tests(self, testdir):
        testdir.makepyfile(
            """
            import pytest

            @pytest.fixture
            def resource():
                yield
                pytest.fail("cleanup failed")

            def test_before():
                pass

            def test_error(resource):
                pass

            def test_after():
                pass
            """
        )
        testdir.runpytest_inprocess("--testmon", "--maxfail=1").assert_outcomes(
            passed=2, errors=1
        )
        # Rerun the error and the unexecuted test, but not the completed pass.
        testdir.runpytest_inprocess("--testmon").assert_outcomes(
            passed=2, errors=1, deselected=1
        )

    def test_interrupted(self, test_a, testdir):
        testdir.runpytest_inprocess("--testmon")

        tf = testdir.makepyfile(
            test_a="""
            def test_1():
                raise KeyboardInterrupt
         """
        )
        tf.setmtime(1800000000)

        testdir.runpytest_subprocess(
            "--testmon",
        )

        # the interrupted test is not saved: it stays unstable
        with CoreTestmonData.for_local_run("") as td:
            td.determine_stable()
            assert td.unstable_test_names == {"test_a.py::test_1"}

    @pytest.mark.xfail(
        strict=True,
        reason="under xdist results are saved in batches of 100; a KeyboardInterrupt loses the "
        "batch in progress, so tests that already ran stay unstable",
    )
    def test_interrupted_xdist(self, test_a, testdir):
        tf2 = testdir.makeconftest(
            """
            import pytest

            @pytest.hookimpl
            def pytest_configure(config):
                global plugin_config
                plugin_config = config


            @pytest.hookimpl
            def pytest_runtest_logreport(report):
                if not hasattr(plugin_config, "workerinput") and report.nodeid.endswith("test_6"):
                    raise KeyboardInterrupt
         """
        )

        tf = testdir.makepyfile(
            test_a="""
            import time
            def test_1():
                a = 1

            def test_2():
                a = 1

            def test_3():
                a = 1

            def test_3b():
                a = 1

            def test_4():
                a = 1

            def test_5():
                time.sleep(2)

            def test_6():
                a = 1

            def test_7():
                a = 1

         """
        )
        result = testdir.runpytest_subprocess("--testmon", "-n1", "-v")
        with CoreTestmonData.for_local_run("") as testmon_data:
            testmon_data.determine_stable()
            assert "test_a.py::test_1" not in testmon_data.unstable_test_names
            assert "test_a.py::test_7" in testmon_data.unstable_test_names
            assert result.ret == 2, result

    def test_interrupted01(self, testdir):
        testdir.makepyfile(
            test_a="""
                import time
                def test_1():
                    pass

                def test_2():
                    time.sleep(0.1)

                def test_3():
                    time.sleep(0.15)
        """
        )
        testdir.runpytest_inprocess("--testmon")

        testdir.makepyfile(
            test_a="""
                import time
                def test_1():
                    time.sleep(0.015)

                def test_2():
                    raise KeyboardInterrupt

                def test_3():
                    time.sleep(0.035)
         """
        )
        with CoreTestmonData.for_local_run("") as td:
            td.determine_stable()
            assert td.unstable_test_names == {
                "test_a.py::test_1",
                "test_a.py::test_2",
                "test_a.py::test_3",
            }

            result = testdir.runpytest_subprocess("--testmon", "-v")
            result.stdout.no_fnmatch_line("*test_a.py::test_2 PASSED*")

            td.determine_stable()
            assert td.unstable_test_names == {"test_a.py::test_2", "test_a.py::test_3"}

    def test_interrupted_chdir(self, testdir):
        testdir.makepyfile(
            test_a="""
                import time
                def test_1():
                    pass

                def test_2():
                    time.sleep(0.1)

                def test_3():
                    time.sleep(0.15)
        """
        )
        testdir.runpytest_inprocess("--testmon")

        testdir.makepyfile(
            test_a="""
                pytest_plugins = ('pytester',)
                import time
                def test_1():
                    time.sleep(0.015)

                def test_2(testdir):
                    raise KeyboardInterrupt

                def test_3():
                    time.sleep(0.035)
         """
        )

        try:
            testdir.runpytest_inprocess("--testmon", "-v")
        except KeyboardInterrupt:
            pass

        testdir.makepyfile(
            test_a="""
                pytest_plugins = ('pytester',)
                import time
                def test_1():
                    time.sleep(0.016)

         """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.stdout.fnmatch_lines("*test_a.py::test_1 PASSED*")

    def test_interrupted_teardown(self, testdir):
        testdir.makepyfile(
            test_a="""
                import time
                import pytest

                @pytest.fixture
                def fixture():
                    yield

                def test_1():
                    pass

                def test_2(fixture):
                    time.sleep(0.1)

                def test_3():
                    time.sleep(0.15)
        """
        )
        testdir.runpytest_inprocess("--testmon")

        testdir.makepyfile(
            test_a="""
                import time
                import pytest

                @pytest.fixture
                def fixture():
                    yield
                    raise KeyboardInterrupt

                def test_1():
                    time.sleep(0.015)

                def test_2(fixture):
                    time.sleep(0.025)

                def test_3():
                    time.sleep(0.035)
         """
        )
        with CoreTestmonData.for_local_run("") as td:
            td.determine_stable()
            assert td.unstable_test_names == {
                "test_a.py::test_1",
                "test_a.py::test_2",
                "test_a.py::test_3",
            }

            testdir.runpytest_subprocess("--testmon")

            td.determine_stable()
            assert td.unstable_test_names == {"test_a.py::test_2", "test_a.py::test_3"}

    def test_outcomes_exit(self, test_a, testdir):
        testdir.runpytest_inprocess("--testmon")

        tf = testdir.makepyfile(
            test_a="""
             def test_1():
                 import pytest
                 pytest.exit("pytest_exit")
         """
        )
        tf.setmtime(1800000000)
        testdir.runpytest_inprocess(
            "--testmon",
        )
        # the exiting test is not saved: it stays unstable
        with CoreTestmonData.for_local_run("") as td:
            td.determine_stable()
            assert td.unstable_test_names == {"test_a.py::test_1"}

    def test_nonfunc_class(self, local_remote, monkeypatch):
        cs1 = CodeSample(
            """\
            class TestA(object):
                def test_one(self):
                    print("1")

                def test_two(self):
                    print("2")
        """
        )

        cs2 = CodeSample(
            """\
            class TestA(object):
                def test_one(self):
                    print("1")

                def test_twob(self):
                    print("2")
        """
        )
        Module(cs2.source_code)

        test_a = local_remote.makepyfile(test_a=cs1.source_code)
        result = local_remote.runpytest_inprocess(
            "--testmon", "test_a.py::TestA::test_one"
        )
        result.assert_outcomes(passed=1)

        local_remote.makepyfile(test_a=cs2.source_code)
        test_a.setmtime(1424880935)
        result = local_remote.runpytest_inprocess("-v", "--testmon")
        result.assert_outcomes(passed=2)

    def test_strange_argparse_handling(self, testdir):
        cs1 = CodeSample(
            """\
            class TestA(object):
                def test_one(self):
                    print("1")

                def test_two(self):
                    print("2")
        """
        )

        testdir.makepyfile(test_a=cs1.source_code)
        result = testdir.runpytest_inprocess(
            "-v", "--testmon", "test_a.py::TestA::test_one"
        )
        result.assert_outcomes(passed=1)

    def test_nonfunc_class_2(self, testdir):
        testdir.parseconfigure()
        cs2 = CodeSample(
            """\
            class TestA(object):
                def test_one(self):
                    print("1")

                def test_twob(self):
                    print("2")
        """
        )
        testdir.makepyfile(test_a=cs2.source_code)

        result = testdir.runpytest_inprocess(
            "-vv",
            "--collectonly",
            "--testmon",
        )
        result.stdout.fnmatch_lines(
            [
                "*test_one*",
            ]
        )

    def test_new(self, local_remote):
        a = local_remote.makepyfile(
            a="""
            def add(a, b):
                a = a
                return a + b

            def subtract(a, b):
                return a - b
        """
        )

        local_remote.makepyfile(
            b="""
            def divide(a, b):
                return a // b

            def multiply(a, b):
                return a * b
        """
        )

        local_remote.makepyfile(
            test_a="""
            from a import add, subtract
            import time

            def test_add():
                assert add(1, 2) == 3

            def test_subtract():
                assert subtract(1, 2) == -1
                    """
        )

        local_remote.makepyfile(
            test_b="""
            import unittest

            from b import multiply, divide

            class TestB(unittest.TestCase):
                def test_multiply(self):
                    self.assertEqual(multiply(1, 2), 2)

                def test_divide(self):
                    self.assertEqual(divide(1, 2), 0)
        """
        )
        local_remote.makepyfile(
            test_ab="""
            from a import add
            from b import multiply
            def test_add_and_multiply():
                assert add(2, 3) == 5
                assert multiply(2, 3) == 6
        """
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=5)
        result = local_remote.runpytest_inprocess("--testmon")
        # nothing changed: unchanged files are not even collected, so nothing is deselected either
        result.assert_outcomes()
        result.stdout.fnmatch_lines(["*changed files: 0, unchanged files: 5*"])
        a.setmtime(1424880935)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)

    def test_file_without_tests_that_gains_one_is_collected(self, local_remote):
        # The file had a fingerprint (test_a depends on it) and no test of its own. It
        # counted as an unchanged file, and those are not collected.
        local_remote.makepyfile(test_helpers="def helper():\n    return 1\n")
        local_remote.makepyfile(
            test_a="""
            from test_helpers import helper

            def test_a():
                assert helper() == 1
        """
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        local_remote.makepyfile(
            test_helpers="""
            def helper():
                return 1

            def test_in_helpers():
                assert helper() == 2
        """
        )
        result = local_remote.runpytest_inprocess("--testmon")

        # test_a does not run: a function that is added changes no other block.
        result.assert_outcomes(failed=1)

    def test_new_igco(self, local_remote):
        a = local_remote.makepyfile(
            a="""
            def add(a, b):
                a = a
                return a + b

            def subtract(a, b):
                return a - b
        """
        )

        local_remote.makepyfile(
            b="""
            def divide(a, b):
                return a // b

            def multiply(a, b):
                return a * b
        """
        )

        local_remote.makepyfile(
            test_a="""
            from a import add, subtract
            import time

            def test_add():
                assert add(1, 2) == 3

            def test_subtract():
                assert subtract(1, 2) == -1
                    """
        )

        local_remote.makepyfile(
            test_b="""
            import unittest

            from b import multiply, divide

            class TestB(unittest.TestCase):
                def test_multiply(self):
                    self.assertEqual(multiply(1, 2), 2)

                def test_divide(self):
                    self.assertEqual(divide(1, 2), 0)
        """
        )
        local_remote.makepyfile(
            test_ab="""
            from a import add
            from b import multiply
            def test_add_and_multiply():
                assert add(2, 3) == 5
                assert multiply(2, 3) == 6
        """
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=5)
        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*0 items*",  # "collected 0 items", or "2 workers [0 items]" under xdist
            ]
        )
        a.setmtime(1424880935)
        result = local_remote.runpytest_inprocess("--testmon")
        # same content, new mtime: nothing runs (the summary line varies with warnings/flavour)
        result.assert_outcomes()

    def test_new_subdir(self, local_remote):
        src_a = """
            def add(a, b):
                a = a
                return a + b

            def subtract(a, b):
                return a - b
        """

        src_b = """
            def divide(a, b):
                return a // b

            def multiply(a, b):
                return a * b
        """
        src_test_a = """
            from source.a import add, subtract
            import time

            def test_add():
                assert add(1, 2) == 3

            def test_subtract():
                assert subtract(1, 2) == -1
                    """

        src_test_b = """
            import unittest

            from source.b import multiply, divide

            class TestB(unittest.TestCase):
                def test_multiply(self):
                    self.assertEqual(multiply(1, 2), 2)

                def test_divide(self):
                    self.assertEqual(divide(1, 2), 0)
        """
        src_test_ab = """
            from source.a import add
            from source.b import multiply
            def test_add_and_multiply():
                assert add(2, 3) == 5
                assert multiply(2, 3) == 6
        """

        source_subdir_path = local_remote.mkpydir("source")
        tests_subdir_path = local_remote.mkpydir("testing")

        a = write_source_code_to_a_file(source_subdir_path / "a.py", src_a)
        write_source_code_to_a_file(source_subdir_path / "b.py", src_b)
        write_source_code_to_a_file(tests_subdir_path / "test_a.py", src_test_a)
        write_source_code_to_a_file(tests_subdir_path / "test_b.py", src_test_b)
        write_source_code_to_a_file(tests_subdir_path / "test_ab.py", src_test_ab)

        result = local_remote.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*5 passed*",
            ]
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)
        a.setmtime(1424880935)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)

    def test_different_subdirs_execution(self, testdir):
        testdir.makefile(".ini", pytest="")
        src_a = """
            def add(a, b):
                a = a
                return a + b

            def subtract(a, b):
                return a - b
        """

        src_b = """
            def divide(a, b):
                return a // b

            def multiply(a, b):
                return a * b
        """
        src_test_a = """
            import sys
            sys.path.append('..')
            from source.a import add, subtract
            import time

            def test_add():
                assert add(1, 2) == 3

            def test_subtract():
                assert subtract(1, 2) == -1
                    """

        src_test_b = """
            from source.b import multiply, divide

            class TestB:
                def test_multiply(self):
                    assert multiply(1, 2) ==  2

                def test_divide(self):
                    assert divide(1, 2) == 0
        """
        src_test_ab = """
            from source.a import add
            from source.b import multiply
            def test_add_and_multiply():
                assert add(2, 3) == 5
                assert multiply(2, 3) == 6
        """

        source_subdir_path = testdir.mkpydir("source")
        tests_subdir_path = testdir.mkdir("tests")

        a = write_source_code_to_a_file(source_subdir_path / "a.py", src_a)
        write_source_code_to_a_file(source_subdir_path / "b.py", src_b)
        write_source_code_to_a_file(tests_subdir_path / "test_a.py", src_test_a)
        write_source_code_to_a_file(tests_subdir_path / "test_b.py", src_test_b)
        write_source_code_to_a_file(tests_subdir_path / "test_ab.py", src_test_ab)

        result = testdir.runpytest_inprocess("--testmon", syspathinsert=True)
        result.assert_outcomes(passed=5)
        result = testdir.runpytest_inprocess("--testmon", syspathinsert=True)

        result.assert_outcomes(passed=0, failed=0)

        a.setmtime(1424880935)
        os.chdir(tests_subdir_path)
        result = testdir.runpytest_subprocess(
            "--testmon", "-c", "../pytest.ini", "--rootdir=.."
        )
        result.assert_outcomes(passed=0, failed=0)

    def test_remove_lib(self, local_remote):
        lib = local_remote.makepyfile(
            lib="""
            def a():
                return 1
        """
        )

        local_remote.makepyfile(
            test_a="""
            try:
                from lib import a
            except:
                pass

            def test_a():
                assert a() == 1
            """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(1, 0, 0)
        time.sleep(0.01)
        lib.remove()
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(0, 0, 1)

    def test_newr(self, testdir):
        a = testdir.makepyfile(
            a="""
            def add(a, b):
                a = a
                return a + b

            def subtract(a, b):
                return a - b
        """
        )

        testdir.makepyfile(
            b="""
            def divide(a, b):
                return a // b

            def multiply(a, b):
                return a * b
        """
        )

        testdir.makepyfile(
            a_test="""
            from a import add, subtract
            import time

            def test_add():
                assert add(1, 2) == 3

            def test_subtract():
                assert subtract(1, 2) == -1
                    """
        )

        testdir.makepyfile(
            b_test="""
            import unittest

            from b import multiply, divide

            class TestB(unittest.TestCase):
                def test_multiply(self):
                    self.assertEqual(multiply(1, 2), 2)

                def test_divide(self):
                    self.assertEqual(divide(1, 2), 0)
        """
        )

        testdir.makepyfile(
            ab_test="""
            from a import add
            from b import multiply
            def test_add_and_multiply():
                assert add(2, 3) == 5
                assert multiply(2, 3) == 6
        """
        )
        result = testdir.runpytest_inprocess(
            "--testmon",
        )
        result.assert_outcomes(passed=5)
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)
        a.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=0, failed=0)

    def test_new2(self, local_remote):
        a = local_remote.makepyfile(
            a="""
            def add(a, b):
                return a + b
        """
        )

        local_remote.makepyfile(
            test_a="""
            from a import add

            def test_add():
                assert add(1, 2) == 3
                    """
        )

        result = local_remote.runpytest_inprocess(
            "--testmon",
        )
        result.assert_outcomes(passed=1)

        a = local_remote.makepyfile(
            a="""
            def add(a, b):
                return a + b + 0
        """
        )
        a.setmtime(1424880935)
        result = local_remote.runpytest_inprocess(
            "--testmon",
        )
        result.stdout.fnmatch_lines(
            [
                "*passed*",
            ]
        )

    def test_zero_lines_touched(self, local_remote):
        local_remote.makepyfile(
            test_c="""
            import unittest

            class TestA(unittest.TestCase):
                @unittest.skip('')
                def test_add(self):
                    pass
        """
        )
        result = local_remote.runpytest_inprocess(
            "--testmon",
        )
        result.stdout.fnmatch_lines(
            [
                "*1 skipped*",
            ]
        )

    @pytest.mark.xfail(
        sys.platform == "win32", reason="handle of a subprocess is not released"
    )
    def test_changed_data_version(self, testdir, monkeypatch):
        testdir.makepyfile(
            test_pass="""
            def test_pass():
                pass
        """
        )
        result = testdir.runpytest_inprocess("--testmon")
        assert result.ret == 0

        # Now change the data version and check py.test then refuses to run
        monkeypatch.setattr(db, "DATA_VERSION", db.DATA_VERSION + 1)
        result = testdir.runpytest_inprocess("--testmon")

        result.stdout.fnmatch_lines(
            [
                ("*new DB*"),
            ]
        )

    def test_dependent_testmodule(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
        """
        )
        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                pass
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0

        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                pass
                pass
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0
        result.stdout.fnmatch_lines(
            [
                "*1 passed*",
            ]
        )

    def test_track_pytest_equal(self, testdir, monkeypatch):
        a = testdir.makepyfile(
            test_a="""\
                        def test_1():
                            a=1
                    """
        )

        def func():
            testdir.runpytest_inprocess("test_a.py")

        deps = track_it(testdir, func)
        assert {
            os.path.relpath(
                a.strpath, testdir.tmpdir.strpath
            ): create_fingerprint_source(
                """\
                                                    def test_1():
                                                        a=1
                                                """,
                {1, 2},
            )
        } == deps

    def test_run_dissapearing(self, testdir):
        a = testdir.makepyfile(
            test_a="""\
            import sys
            import os
            with open('b73003.py', 'w') as f:
                f.write("print('printing from b73003.py')")
            sys.path.append('.')
            import b73003
            os.remove('b73003.py')
        """
        )

        def f():
            coveragetest.import_local_file("test_a")

        deps = track_it(testdir, f)
        assert os.path.relpath(a.strpath, testdir.tmpdir.strpath) in deps
        assert len(deps) == 1

    def test_report_roundtrip(self, testdir):
        class PlugRereport:
            def pytest_runtest_protocol(self, item, nextitem):
                getattr(item.ihook, "pytest_runtest_logreport")
                # hook(report=)
                return True

        testdir.makepyfile(
            """
        def test_a():
            raise Exception('exception from test_a')
        """
        )

        result = testdir.runpytest_inprocess(
            "-s",
            "-v",
            "-p",
            "no:assertion",
            plugins=[PlugRereport()],
        )

        result.assert_outcomes(
            passed=0, failed=0, skipped=0, errors=0, xpassed=0, xfailed=0
        )

    def test_dependent_testmodule2(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
        """
        )
        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                pass
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0

        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                pass
                pass
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0
        result.assert_outcomes(passed=1)

    def test_dependent_testmodule2_subdir(self, local_remote):
        tests_subdir_path = local_remote.mkpydir("subdir")

        src_test_a = """
            def test_1():
                pass
        """

        local_remote.makepyfile(
            test_b="""
                    import subdir.test_a
                    def test_2():
                        pass
                """
        )

        write_source_code_to_a_file(tests_subdir_path / "test_a.py", src_test_a)

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0

        local_remote.makepyfile(
            test_b="""
            import subdir.test_a
            def test_2():
                pass
                pass
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        assert result.ret == 0
        result.assert_outcomes(passed=1)

    def test_dependent_testmodule_failures_accumulating(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
        """
        )
        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                test_a.test_1()
                raise Exception()
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(1, 0, 1)

        tf = local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                pass
        """
        )
        tf.setmtime(1)
        result = local_remote.runpytest_inprocess("--testmon-forceselect", "--lf")
        assert result.ret == 0
        result.assert_outcomes(1, 0, 0)

    def test_dependent_testmodule_collect_ignore_error(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass

            def a():
                pass
        """
        )
        local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                test_a.a()
                pass
                        """
        )
        local_remote.runpytest_inprocess("--testmon")

        tf = local_remote.makepyfile(
            test_b="""
            import test_a
            def test_2():
                test_a.a()
                pass
                pass
        """
        )
        tf.setmtime(1)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)

    def test_collection_not_abort(self, local_remote):
        local_remote.makepyfile(
            test_collection_not_abort="""
            def test_1():
                1

            def test_2():
                assert False
                """
        )

        local_remote.runpytest_inprocess("--testmon")

        tf = local_remote.makepyfile(
            test_collection_not_abort="""
            def test_1():
                2

            def test_2():
                assert False
        """
        )
        tf.setmtime(1)

        result = local_remote.runpytest_inprocess("-v", "--testmon")

        result.stdout.re_match_lines(
            [
                ".*test_collection_not_abort.py::test_2 FAILED|FAILED test_collection_not_abort.py::test_2.*",
            ]
        )

    def test_failures_storage_retrieve(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            import pytest

            @pytest.fixture
            def error():
                raise Exception()

            def test_b(error):
                assert 1
        """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(0, 0, 0, 1)

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(0, 0, 0, 1)
        result.stdout.fnmatch_lines(
            [
                "*1 error*",
            ]
        )

    def test_syntax_error(self, testdir):
        testdir.makepyfile(
            test_a="""\
            def test_1():
                pass
        """
        )
        testdir.runpytest_inprocess("--testmon")

        testdir.makepyfile(
            test_a="""\
            def test_1():
                1 = 2
        """
        )
        result = testdir.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(["*ERROR collecting test_a.py*"])

    def test_update_mtimes(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                pass
        """
        )
        testdir.runpytest_inprocess("--testmon")
        testdir.makepyfile(
            test_a="""
            def test_1():
                a=1
                pass
            def test_2():
                pass
        """
        )
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)

        result = testdir.runpytest_inprocess("--testmon-nocollect")
        result.assert_outcomes(passed=0, failed=0, skipped=0)

    def test_change_packages(self, local_remote, mocker):  # , local_remote):
        from testmon.common import get_system_packages

        mocker.patch(
            "testmon.pytest_testmon.get_system_packages",
            return_value=get_system_packages() + ", added_package 1.0.0",
        )

        local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 == 3

            def test_2():
                assert True
                    """
        )
        # the mocking of course doesn't propagate to the xdist workers
        # we have to create the testmondata via local (non-xdist) run
        result = local_remote.runpytest_local_inprocess("--testmon")
        result.assert_outcomes(passed=2)

        mocker.patch(
            "testmon.pytest_testmon.get_system_packages",
            return_value=get_system_packages(),
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=2)

    def test_ignore_packages_change(
        self, testdir, local_remote, mocker
    ):  # , local_remote):
        from testmon.common import get_system_packages_raw

        testdir.makeini(
            """
                        [pytest]
                        testmon_ignore_dependencies = added_package
                                              two
                        """
        )

        packages = set(get_system_packages_raw())
        packages.add(("added_package", "1.0.0"))
        mocker.patch("testmon.common.get_system_packages_raw", return_value=packages)
        local_remote.makepyfile(
            test_a="""
            def test_add():
                assert 1 + 2 == 3

            def test_2():
                assert True
                    """
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=2)

        packages = set(get_system_packages_raw())
        packages.add(("added_package", "2.0.0"))
        mocker.patch("testmon.common.get_system_packages_raw", return_value=packages)

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(0, 0, 0)
        result.assert_outcomes(passed=0, failed=0)


def test_git_files_shas_not_unneccessarily(testdir, git_repo, mocker):
    testdir.makepyfile(
        lib="def a(): return 1",
        test_a="""
        from lib import a
        def test_1():
            assert a() == 1
    """,
    )
    testdir.runpytest_subprocess("--testmon")
    testdir.run("git", "add", ".")

    patched_get_files_shas = mocker.patch(
        "testmon.process_code.noncached_get_files_shas",
        side_effect=noncached_get_files_shas,
    )
    read_source_sha_mock = mocker.patch(
        "testmon.process_code.read_source_sha", side_effect=read_source_sha
    )

    testdir.runpytest_inprocess("--testmon")

    patched_get_files_shas.assert_called_with(testdir.tmpdir.strpath)
    read_source_sha_mock.assert_not_called()


def test_git_shas_mocking_works(testdir, git_repo, mocker):
    testdir.makepyfile(
        lib="def a(): return 1",
        test_a="""
        from lib import a
        def test_1():
            assert a() == 1
    """,
    )

    patched_get_files_shas = mocker.patch(
        "testmon.process_code.noncached_get_files_shas",
        side_effect=noncached_get_files_shas,
    )
    read_source_sha_mock = mocker.patch(
        "testmon.process_code.read_source_sha", side_effect=read_source_sha
    )

    testdir.runpytest_inprocess("--testmon")
    patched_get_files_shas.assert_called_once_with(testdir.tmpdir.strpath)
    assert len(read_source_sha_mock.mock_calls) == 2


UNSKIPPED = "@pytest.mark.skipif(False, reason='')"


class TestFunctionBlocks:
    """A change of a function's signature or decorators affects the tests that ran the function."""

    LIB = """
        import functools

        def one(a=1):
            return a

        @functools.lru_cache(maxsize=1)
        def two():
            return 2
    """
    TEST_A = """
        import lib

        def test_one():
            assert lib.one() == 1

        def test_two():
            assert lib.two() == 2
    """

    @pytest.mark.parametrize(
        "old, new, outcomes",
        [
            ("a=1", "a=2", {"failed": 1}),
            ("maxsize=1", "maxsize=2", {"passed": 1}),
            ("@functools.lru_cache(maxsize=1)", "@functools.cache", {"passed": 1}),
        ],
    )
    def test_only_the_tests_running_the_function(
        self, local_remote, old, new, outcomes
    ):
        local_remote.makepyfile(lib=self.LIB, test_a=self.TEST_A)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=2)

        assert old in self.LIB
        changepyfile(local_remote.testdir, lib=self.LIB.replace(old, new))
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            **outcomes, deselected=0 if local_remote.name == "xdist" else 1
        )

    def test_unskipped_test_runs(self, local_remote):
        test_a = """
            import pytest

            @pytest.mark.skip
            def test_add():
                1/0

            def test_2():
                pass
        """
        local_remote.makepyfile(test_a=test_a)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1, skipped=1)

        # Not removed: an import that nothing reads would change the global block.
        changepyfile(
            local_remote.testdir,
            test_a=test_a.replace("@pytest.mark.skip", UNSKIPPED),
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            failed=1, deselected=0 if local_remote.name == "xdist" else 1
        )

    TWO_TESTS = """
        def test_one():
            pass

        def test_two():
            pass
    """

    @pytest.mark.parametrize(
        "added, outcomes",
        [
            ("def test_new():\n    assert False\n", {"failed": 1}),
            ("def helper():\n    pass\n", {}),
        ],
    )
    def test_added_function_leaves_the_tests_of_the_file(
        self, local_remote, added, outcomes
    ):
        test_a = textwrap.dedent(self.TWO_TESTS)
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=2)

        changepyfile(local_remote.testdir, test_a=test_a + "\n" + added)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            **outcomes, deselected=0 if local_remote.name == "xdist" else 2
        )
        # The file was collected, so the next run can skip it again.
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            **outcomes,
            deselected=0 if local_remote.name == "xdist" or not outcomes else 2,
        )

    def test_added_test_method_runs_alone(self, local_remote):
        test_a = textwrap.dedent(
            """
            class TestA:
                def test_one(self):
                    pass

                def test_two(self):
                    pass
            """
        )
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=2)

        changepyfile(
            local_remote.testdir,
            test_a=test_a + "\n    def test_new(self):\n        assert False\n",
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            failed=1, deselected=0 if local_remote.name == "xdist" else 2
        )

    @pytest.mark.parametrize(
        "source",
        [
            """
            class TestGroup:
                def setup_class(self):
                    self.values = ["A", "B"]

                def test_a(self):
                    assert "A" in self.values

                def test_b(self):
                    assert "B" in self.values
            """,
            """
            def setup_module(module):
                module.values = ["A", "B"]

            def test_a():
                assert "A" in values

            def test_b():
                assert "B" in values
            """,
        ],
        ids=["class", "module"],
    )
    def test_shared_xunit_setup_change_selects_all_consumers(self, testdir, source):
        source = textwrap.dedent(source)
        testdir.makeini("[pytest]")
        testdir.makepyfile(
            test_group=source, test_unrelated="def test_unrelated(): pass"
        )
        testdir.runpytest_inprocess("--testmon").assert_outcomes(passed=3)

        changepyfile(testdir, test_group=source.replace('["A", "B"]', '["A"]'))
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=1, failed=1)
        result.stdout.fnmatch_lines(["*test_group.py*test_b FAILED*"])

    def test_inherited_test_is_found_in_the_other_file(self, local_remote):
        """A test added to a base class is a new test of the subclasses, wherever they are."""
        base = textwrap.dedent(
            """
            class Base:
                def test_one(self):
                    pass
            """
        )
        local_remote.makepyfile(
            base=base,
            test_a="""
                from base import Base

                class TestA(Base):
                    pass
            """,
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        changepyfile(
            local_remote.testdir,
            base=base + "\n    def test_new(self):\n        assert False\n",
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1, failed=1)

    def test_changed_test_file_of_another_name(self, local_remote):
        """A file that holds tests although python_files does not match it."""
        checks = "def test_one():\n    pass\n"
        local_remote.makepyfile(checks=checks)
        local_remote.runpytest_inprocess("--testmon", "checks.py").assert_outcomes(
            passed=1
        )

        changepyfile(
            local_remote.testdir,
            checks=checks + "\ndef test_new():\n    assert False\n",
        )
        local_remote.runpytest_inprocess("--testmon", "-k", "nothing", "checks.py")
        result = local_remote.runpytest_inprocess("--testmon", "checks.py")
        result.assert_outcomes(
            failed=1, deselected=0 if local_remote.name == "xdist" else 1
        )

    def test_added_test_waits_for_a_run_that_collects_its_file(self, local_remote):
        """Shards: the run that judges the change of a file is not the one that collects it."""
        test_a = textwrap.dedent(self.TWO_TESTS)
        test_b = "def test_b():\n    pass\n"
        local_remote.makepyfile(test_a=test_a, test_b=test_b)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=3)

        changepyfile(
            local_remote.testdir,
            test_a=test_a + "\ndef test_new():\n    assert False\n",
        )
        result = local_remote.runpytest_inprocess("--testmon", "test_b.py")
        result.assert_outcomes()
        for _ in range(2):  # it failed, so it runs again
            result = local_remote.runpytest_inprocess("--testmon")
            result.assert_outcomes(
                failed=1, deselected=0 if local_remote.name == "xdist" else 2
            )

    def test_deselected_added_test_runs_later(self, local_remote):
        test_a = textwrap.dedent(self.TWO_TESTS)
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=2)

        changepyfile(
            local_remote.testdir,
            test_a=test_a + "\ndef test_new():\n    assert False\n",
        )
        local_remote.runpytest_inprocess("--testmon", "-k", "test_one")
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            failed=1, deselected=0 if local_remote.name == "xdist" else 2
        )

    def test_overriding_method_affects_the_tests_of_the_file(self, local_remote):
        lib = """
            class Base:
                def value(self):
                    return 1

            class Derived(Base):
                def other(self):
                    return 0
        """
        local_remote.makepyfile(
            lib=lib,
            test_a="""
                import lib

                def test_value():
                    derived = lib.Derived()
                    assert derived.other() == 0
                    assert derived.value() == 1
            """,
        )
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        changepyfile(
            local_remote.testdir,
            lib=textwrap.dedent(lib) + "\n    def value(self):\n        return 2\n",
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)

    def test_added_test_runs_in_every_environment(self, local_remote):
        """The storage may know the new version of the file from another environment."""
        test_a = textwrap.dedent(self.TWO_TESTS)
        local_remote.makepyfile(test_a=test_a)
        for environment in ("a", "b"):
            result = local_remote.runpytest_inprocess(
                "--testmon", f"--testmon-env={environment}"
            )
            result.assert_outcomes(passed=2)

        changepyfile(
            local_remote.testdir,
            test_a=test_a + "\ndef test_new():\n    assert False\n",
        )
        for environment in ("a", "b"):
            result = local_remote.runpytest_inprocess(
                "--testmon", f"--testmon-env={environment}"
            )
            result.assert_outcomes(
                failed=1, deselected=0 if local_remote.name == "xdist" else 2
            )

    @pytest.mark.parametrize(
        "added",
        [
            "def setup_function():\n    raise Exception\n",
            "def setup_module():\n    raise Exception\n",
            "import pytest\n\n@pytest.fixture(autouse=True)\ndef broken():\n"
            "    raise Exception\n",
        ],
    )
    def test_added_function_that_pytest_finds_by_name(self, local_remote, added):
        test_a = "def test_one():\n    pass\n"
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        changepyfile(local_remote.testdir, test_a=added + "\n" + test_a)
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(errors=1)

    def test_fixture_made_autouse(self, local_remote):
        test_a = textwrap.dedent(
            """
            import pytest

            @pytest.fixture
            def broken():
                raise Exception

            def test_one():
                pass
            """
        )
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        changepyfile(
            local_remote.testdir,
            test_a=test_a.replace("@pytest.fixture", "@pytest.fixture(autouse=True)"),
        )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(errors=1)

    @pytest.mark.parametrize("base_file", [False, True])
    def test_unskipped_inherited_test_runs(self, local_remote, base_file):
        """The test's node id names the class it is collected in, not the one defining it."""
        base = textwrap.dedent(
            """
            import pytest

            class BaseChecks:
                @pytest.mark.skip
                def test_ready(self):
                    assert False
            """
        )
        test_a = textwrap.dedent(
            """
            class TestChecks(BaseChecks):
                pass

            def test_other():
                pass
            """
        )
        if base_file:
            local_remote.makepyfile(
                base=base, test_a="from base import BaseChecks\n" + test_a
            )
        else:
            local_remote.makepyfile(test_a=base + test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(
            passed=1, skipped=1
        )

        if base_file:
            changepyfile(
                local_remote.testdir, base=base.replace("@pytest.mark.skip", UNSKIPPED)
            )
        else:
            changepyfile(
                local_remote.testdir,
                test_a=(base + test_a).replace("@pytest.mark.skip", UNSKIPPED),
            )
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            failed=1, deselected=0 if local_remote.name == "xdist" else 1
        )

    def test_parametrize_gets_a_value(self, local_remote):
        test_a = """
            import pytest

            @pytest.mark.parametrize("a", [1, 2])
            def test_add(a):
                assert a < 3

            def test_2():
                pass
        """
        local_remote.makepyfile(test_a=test_a)
        local_remote.runpytest_inprocess("--testmon").assert_outcomes(passed=3)

        changepyfile(local_remote.testdir, test_a=test_a.replace("[1, 2]", "[1, 2, 3]"))
        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(
            passed=2, failed=1, deselected=0 if local_remote.name == "xdist" else 1
        )


class TestPytestCollectionPhase:
    def test_affected_unittest_test_survives_a_run_that_only_collects(self, testdir):
        """It was forgotten there, as a test that is gone, and its file skipped from then on."""
        testdir.makepyfile(
            lib="""
            def f():
                return 1
        """,
            test_a="""
            import unittest
            import lib

            class T(unittest.TestCase):
                def test_a(self):
                    assert lib.f() == 1

            def test_stable():
                pass
        """,
        )
        testdir.runpytest_inprocess("--testmon").assert_outcomes(passed=2)

        changepyfile(
            testdir,
            lib="""
            def f():
                return 22
        """,
        )
        testdir.runpytest_inprocess("--testmon", "--collect-only")
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1, deselected=1)

    def test_first_test_in_a_file_other_tests_execute(self, testdir):
        """It has fingerprints and no test of its own that could be affected."""
        testdir.makepyfile(
            test_helpers="""
            def helper():
                return 1
        """,
            test_a="""
            from test_helpers import helper

            def test_a():
                assert helper() == 1
        """,
        )
        testdir.runpytest_inprocess("--testmon").assert_outcomes(passed=1)

        changepyfile(
            testdir,
            test_helpers="""
            def helper():
                return 1

            def test_new():
                assert False
        """,
        )
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)  # test_a.py is not collected

    def test_sync_after_collectionerror(self, local_remote):
        local_remote.makepyfile(
            test_a="""
                def test_0():
                    pass

                def test_2():
                    pass
            """
        )
        local_remote.runpytest_inprocess(
            "--testmon",
        )
        local_remote.makepyfile(
            test_a="""
                def test_0():
                    pass

                def test_2():
                    try: # This is wrong syntax and will cause collection error.
            """
        )
        local_remote.runpytest_inprocess(
            "--testmon",
        )
        local_remote.makepyfile(
            test_a="""
                def test_0():
                    pass

                def test_2():
                    print(1)
            """
        )
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.stdout.re_match_lines([".*(test_2 PASSED|PASSED test_a\\.py::test_2).*"])

    def test_retry_after_partial_worker_collection(self, local_remote):
        pytest.importorskip("xdist")
        args = ("--testmon", "-n", "2")
        local_remote.testdir.makeconftest("""
            from pathlib import Path
            def pytest_generate_tests(metafunc):
                if metafunc.function.__name__ == "test_new" and Path("bad.flag").exists():
                    raise ValueError("collection temporarily failed")
        """)
        original = "def test_good(): pass\nclass TestGroup:\n    pass\n"
        local_remote.makepyfile(test_trial=original)
        local_remote.runpytest_inprocess(*args).assert_outcomes(passed=1)
        changepyfile(
            local_remote.testdir,
            test_trial=original + "    def test_new(self): assert False\n",
        )
        flag = local_remote.testdir.tmpdir / "bad.flag"
        flag.ensure()
        result = local_remote.runpytest_inprocess(*args)
        result.stdout.fnmatch_lines(["*ValueError: collection temporarily failed*"])
        flag.remove()
        retry = local_remote.runpytest_inprocess(*args)
        retry.stdout.fnmatch_lines(["FAILED test_trial.py::TestGroup::test_new*"])
        assert retry.ret == pytest.ExitCode.TESTS_FAILED

    def test_xdist_group(self, local_remote):
        """With --dist loadgroup, xdist before 3.9 appends "@group" to the node ids of
        grouped tests, after they are collected. The names testmon stores and compares
        do not have it."""
        pytest.importorskip("xdist")
        args = ("--testmon", "-n", "2", "--dist", "loadgroup", "-v")
        local_remote.makepyfile(
            lib="def one():\n    return 1\n",
            test_a="""
                import pytest
                from lib import one

                @pytest.mark.xdist_group("first")
                @pytest.mark.parametrize("value", ["x", "y@z"])
                def test_grouped(value):
                    assert one() == 1

                @pytest.mark.xdist_group("second")
                class TestGrouped:
                    def test_passes(self):
                        pass

                    def test_fails(self):
                        assert False

                def test_plain():
                    pass
            """,
        )
        local_remote.runpytest_inprocess(*args).assert_outcomes(passed=4, failed=1)
        names = {n for n in local_remote.td.all_tests if "<collected>" not in n}
        assert names == {
            "test_a.py::test_grouped[x]",
            "test_a.py::test_grouped[y@z]",
            "test_a.py::TestGrouped::test_passes",
            "test_a.py::TestGrouped::test_fails",
            "test_a.py::test_plain",
        }

        # Only the failed test runs again, also without the groups in the names.
        local_remote.runpytest_inprocess(*args).assert_outcomes(failed=1)
        local_remote.runpytest_inprocess("--testmon", "-n", "2").assert_outcomes(
            failed=1
        )

        changepyfile(local_remote.testdir, lib="def one():\n    return 2 - 1\n")
        local_remote.runpytest_inprocess(*args).assert_outcomes(passed=2, failed=1)

    @pytest.mark.parametrize("dist", ["load", "loadgroup"])
    def test_node_id_of_another_plugin(self, local_remote, dist):
        """A plugin copies a test and gives the copy its own node id. The result of the
        copy must not hide the failure of the original."""
        args = ["--testmon"]
        if dist == "loadgroup":
            pytest.importorskip("xdist")
            args += ["-n", "2", "--dist", dist]
        local_remote.testdir.makeconftest("""
            import copy

            def pytest_collection_modifyitems(items):
                for item in list(items):
                    clone = copy.copy(item)
                    if hasattr(item, "_id"):  # pytest 9.2
                        clone._id = item.parent.id.child(item.name + "-copy")
                    else:
                        clone._nodeid = item.nodeid + "-copy"
                    clone.obj = lambda: None
                    clone._initrequest()
                    items.append(clone)
        """)
        local_remote.makepyfile(
            test_a="""
                import pytest

                @pytest.mark.xdist_group("db@east")
                def test_fails():
                    assert False
            """
        )
        local_remote.runpytest_inprocess(*args).assert_outcomes(passed=1, failed=1)
        assert local_remote.td.all_tests["test_a.py::test_fails"]["failed"]

        again = local_remote.runpytest_inprocess(*args)
        assert again.parseoutcomes().get("failed") == 1
        assert again.ret == pytest.ExitCode.TESTS_FAILED

    def test_xdist_group_in_a_partial_run(self, local_remote):
        """A run of named tests is no complete collection, which would remove a wrong name."""
        pytest.importorskip("xdist")
        local_remote.makepyfile(
            test_a="""
                import pytest

                @pytest.mark.xdist_group("db@east")
                def test_db():
                    pass
            """
        )
        local_remote.runpytest_inprocess(
            "--testmon", "-n", "2", "--dist", "loadgroup", "test_a.py::test_db"
        ).assert_outcomes(passed=1)
        names = {n for n in local_remote.td.all_tests if "<collected>" not in n}
        assert names == {"test_a.py::test_db"}


while_running_condition = Condition()


class TestmonCollect:
    @pytest.mark.xfail(
        strict=True,
        reason="on a new DB files are fingerprinted after the run, so a change made while the "
        "tests execute becomes the baseline and is missed by the next run",
    )
    def test_change_while_running_no_data(self, testdir):
        def make_second_version(condition):
            with condition:
                condition.wait()
                t = testdir.makepyfile(test_a=test_template.replace("$r", "2 == 3"))
                t.setmtime(2640053809)

        test_template = """
                import tests.test_testmon

                with tests.test_testmon.while_running_condition:
                    tests.test_testmon.while_running_condition.notify()

                def test_1():
                    assert $r
            """

        testdir.makepyfile(test_a=test_template.replace("$r", "1 == 1"))
        thread = Thread(
            target=make_second_version, args=(while_running_condition,)
        )  # wait for the
        # test execution and change test_a.py to version 2
        thread.start()
        testdir.runpytest_inprocess(
            "--testmon",
        )
        thread.join()

        result = testdir.runpytest_inprocess("--testmon")
        result.stdout.fnmatch_lines(
            [
                "*1 failed*",
            ]
        )

    def test_change_while_running_with_data(self, testdir):
        def make_third_version(condition):
            with condition:
                condition.wait()
                t = testdir.makepyfile(test_a=test_template.replace("$r", "2 == 3"))
                t.setmtime(2640053809)

        test_template = """
                    import tests.test_testmon

                    with tests.test_testmon.while_running_condition:
                        tests.test_testmon.while_running_condition.notify()

                    def test_1():
                        assert $r
                """

        # creating test v1
        testdir.makepyfile(test_a=test_template.replace("$r", "1 == 1"))

        # executing testmon to create data
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)

        # creating test v2
        file = testdir.makepyfile(test_a=test_template.replace("$r", "2 == 2"))
        file.setmtime(2640044809)

        # creating test v3 and waiting to replace test's code
        thread = Thread(target=make_third_version, args=(while_running_condition,))
        thread.start()

        result = testdir.runpytest_inprocess("--testmon")

        result.assert_outcomes(passed=1)

        thread.join()

        # executing test v3
        result = testdir.runpytest_inprocess("--testmon")
        result.assert_outcomes(failed=1)

    def test_failed_setup_phase(self, testdir):
        testdir.makepyfile(
            fixture="""
                import pytest

                @pytest.fixture
                def fixturetest():
                    raise Exception("from fixture")
        """,
            test_a="""
            from fixture import fixturetest
            def test_1(fixturetest):
                pass
        """,
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        with CoreTestmonData.for_local_run("") as td:
            td.determine_stable()
            assert td.all_files == {"fixture.py", "test_a.py"}

    def test_remove_dependent_file_subdir_1(self, testdir):
        source_subdir_path = testdir.mkpydir("source")
        src_a = """
            def add(a, b):
                return a + b
            """

        source_file = write_source_code_to_a_file(source_subdir_path / "a.py", src_a)

        src_test_a = """
                from source.a import add
                def test_add():
                    assert add(1, 2) == 3
                """
        tests_subdir_path = testdir.mkpydir("testing")

        write_source_code_to_a_file(tests_subdir_path / "test_a.py", src_test_a)

        result = testdir.runpytest_inprocess("--testmon")
        assert result.ret == 0

        source_file.remove()
        result = testdir.runpytest_inprocess("--testmon", "--tb=long", "-v")

        result.stdout.fnmatch_lines(
            [
                "*ImportError*",
            ]
        )

    def test_remove_dependent_file_subdir_2(self, testdir):
        source_subdir_path = testdir.mkpydir("source")
        tests_subdir_path = testdir.mkpydir("testing")
        src = """
            def add(a, b):
                return a + b
            """
        sourcefile = write_source_code_to_a_file(source_subdir_path / "a.py", src)

        src_2 = """
                def test_add():
                    from source.a import add
                    assert add(1, 2) == 3
                """
        write_source_code_to_a_file(tests_subdir_path / "test_a.py", src_2)

        result = testdir.runpytest_inprocess("--testmon")
        assert result.ret == 0

        sourcefile.remove()
        result = testdir.runpytest_inprocess("--testmon", "--tb=long", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_a.py::test_add FAILED*",
            ]
        )

    def test_remove_dependent_file(self, local_remote):
        local_remote.makepyfile(
            lib="""
                def oneminus(a):
                    return a - 1
        """,
            test_a="""
                from lib import oneminus
                def test_1():
                    oneminus(1)
        """,
        )
        local_remote.runpytest_inprocess(
            "--testmon",
        )
        f = local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
        """
        )
        f.setmtime(12345)
        local_remote.runpytest_inprocess(
            "--testmon",
        )
        td = local_remote.td
        assert set(td.db.filenames(td.exec_id)) == {"test_a.py"}

    def test_pytest_k_deselect(self, local_remote):
        if local_remote.name == "xdist":
            pytest.xfail(
                "under xdist, tests deselected by -k or externally in the previous run are not collected again"
            )
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                pass
        """
        )
        local_remote.runpytest_inprocess("--testmon", "-k test_1")
        time.sleep(0.1)
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                print()
        """
        )
        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_2 PASSED*",
            ]
        )

    def test_pytest_argument_deselect(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                pass
        """
        )

        testdir.runpytest_inprocess("--testmon", "test_a.py::test_1")
        time.sleep(0.1)
        testdir.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                print()
        """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_2 PASSED*",
            ]
        )

    def test_unittest_method_that_never_ran_is_collected(self, local_remote):
        # pytest does not make the tests of a TestCase from Python names, so test_2
        # was not known after the first run. Its file, whose known tests were stable,
        # was then not collected.
        case = """
            import unittest

            class TestB(unittest.TestCase):
                def test_1(self):
                    pass

                def test_2(self):
                    {body}
        """
        local_remote.makepyfile(test_b=case.format(body="pass"))
        local_remote.runpytest_inprocess("--testmon", "test_b.py::TestB::test_1")

        local_remote.makepyfile(test_b=case.format(body="assert False"))
        result = local_remote.runpytest_inprocess("--testmon")

        # test_1 is deselected; an xdist controller does not say so.
        outcomes = result.parseoutcomes()
        assert outcomes["failed"] == 1 and "passed" not in outcomes

    def test_test_that_pytest_was_not_started_for_is_collected(self, local_remote):
        # As test_pytest_argument_deselect, in every flavour: an xdist controller
        # hears from its workers only of the test pytest was started for.
        local_remote.makepyfile(
            test_a="def test_1():\n    pass\n\ndef test_2():\n    pass\n"
        )
        local_remote.runpytest_inprocess("--testmon", "test_a.py::test_1")

        local_remote.makepyfile(
            test_a="def test_1():\n    pass\n\ndef test_2():\n    assert False\n"
        )
        result = local_remote.runpytest_inprocess("--testmon")

        outcomes = result.parseoutcomes()
        assert outcomes["failed"] == 1 and "passed" not in outcomes

    def test_pytest_specified_test_noselect(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                pass
        """
        )

        local_remote.runpytest_inprocess("--testmon")
        result = local_remote.runpytest_inprocess(
            "--testmon", "-v", "test_a.py::test_1"
        )
        result.stdout.re_match_lines(
            [
                (
                    ".*: selection automatically deactivated "
                    "because you selected tests manually.*"
                ),
                ".*(test_1 PASSED|PASSED test_a\\.py::test_1).*",
            ]
        )

    def test_external_deselect_garbage(self, local_remote):
        if local_remote.name == "xdist":
            pytest.xfail(
                "under xdist, tests deselected by -k or externally in the previous run are not collected again"
            )
        local_remote.makepyfile(
            test_a="""
            def test_1():
                pass
            def test_2():
                pass
        """
        )
        local_remote.runpytest_inprocess("--testmon")
        time.sleep(0.1)
        local_remote.makepyfile(
            test_a="""
            def test_1():
                print()
            def test_2():
                print(2)
        """
        )
        local_remote.runpytest_inprocess("--testmon", "-v", "-k test_1")
        time.sleep(0.1)
        local_remote.makepyfile(
            test_a="""
            def test_1():
                print()
            def test_2():
                print()
        """
        )

        result = local_remote.runpytest_inprocess("--testmon", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_2 PASSED*",
            ]
        )

    def test_dogfooding_allowed(self, testdir):
        testdir.makepyfile(
            test_a="""
            pytest_plugins = "pytester",
            def test_nested_test(testdir):
                testdir.makepyfile(
                    test_nested='''
                    def test_1():
                        assert True
                '''
                )
                result = testdir.runpytest_inprocess("-v", "--testmon")
                result.assert_outcomes(1, 0, 0)
        """
        )

        result = testdir.runpytest_inprocess("-v", "--testmon")
        result.assert_outcomes(1, 0, 0)


class TestDoctest:
    def test_track_doctest_modules(self, testdir, monkeypatch):
        a = testdir.makepyfile(
            test_a='''\
                        def a():
                            return 1
                        class KLASS:
                            """
                            >>> a()
                            2
                            """
                    '''
        )

        def func():
            testdir.runpytest_inprocess("test_a.py", "--doctest-modules")

        deps = track_it(testdir, func)

    def test_doc_test(self, testdir):
        doctestfile = testdir.maketxtfile(
            test_doc="""
                >>> 1
                1
            """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=1)
        doctestfile.setmtime(1)
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=0, failed=0)

    def test_doctest_modules_identical(self, testdir):
        doctestfile = testdir.makepyfile(
            test_doc='''
                def a():
                    return 1
                class Klass:
                    """
                    >>> a()
                    1
                    """
            '''
        )
        result = testdir.runpytest_inprocess(
            "--doctest-modules", "--testmon", "-v", "-p", "no:assertion"
        )
        result.assert_outcomes(passed=1)
        doctestfile.setmtime(1)
        result = testdir.runpytest_inprocess("--testmon", "-v", "-p", "no:assertion")
        result.assert_outcomes(
            passed=0, failed=0, skipped=0, errors=0, xpassed=0, xfailed=0
        )

    def test_doctest_modules_changed(self, testdir):
        doctestfile = testdir.makepyfile(
            test_doc='''
                def a():
                    return 1
                class Klass:
                    """
                    >>> a()
                    1
                    """
            '''
        )
        result = testdir.runpytest_inprocess("--doctest-modules", "--testmon", "-v")
        result.assert_outcomes(passed=1)
        doctestfile = testdir.makepyfile(
            test_doc='''
                def a():
                    return 1
                class Klass:
                    """
                    >>> a() + 0
                    1
                    """
            '''
        )
        doctestfile.setmtime(1)
        result = testdir.runpytest_inprocess(
            "--testmon",
            "--doctest-modules",
            "-v",
        )
        result.assert_outcomes(passed=1)

    def test_doc_test_changed(self, testdir):
        testdir.maketxtfile(
            test_doc="""
                >>> 1
                1
            """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=1)
        doctestfile = testdir.maketxtfile(
            test_doc="""
                >>> 1 + 0
                1
            """
        )
        doctestfile.setmtime(1)
        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=1)

    def test_doc_test_inderect_change(self, testdir):
        testdir.makepyfile(
            libdoctest="""\
                           def a():
                               return 1
                            """
        )
        testdir.maketxtfile(
            test_doc="""
                >>> import libdoctest
                >>> libdoctest.a()
                1
            """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v", syspathinsert=True)
        result.assert_outcomes(passed=1)
        changepyfile(
            testdir,
            libdoctest="""\
                          def a():
                              return 1 + 0
                          """,
        )

        result = testdir.runpytest_inprocess("--testmon", "-v")
        result.assert_outcomes(passed=1)


class TestLineAlgEssentialProblems:
    def test_add_line_at_beginning(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_a():
                assert 1 + 2 == 3
        """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        testdir.makepyfile(
            test_a="""
            def test_a():
                1/0
                assert 1 + 2 == 3
        """
        )
        result = testdir.runpytest_inprocess(
            "--testmon",
        )
        result.assert_outcomes(failed=1)

    def test_add_line_at_end(self, testdir):
        testdir.makepyfile(
            test_a="""
                   def test_a():
                       assert 1 + 2 == 3
               """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        testdir.makepyfile(
            test_a="""
                   def test_a():
                       assert 1 + 2 == 3
                       1/0
                """
        )
        result = testdir.runpytest_inprocess(
            "--testmon",
        )
        result.assert_outcomes(failed=1)

    def test_remove_method_definition(self, testdir):
        testdir.makepyfile(
            test_a="""
                           def test_1():
                               assert 1 + 2 == 3

                           def test_2():
                               assert 2 + 2 == 4
                       """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        testdir.makepyfile(
            test_a="""
                           def test_1():
                               assert 1 + 2 == 3

                               assert 2 + 2 == 4
                        """
        )
        result = testdir.runpytest_inprocess(
            "--testmon",
        )
        result.assert_outcomes(passed=1)


class TestPrioritization:
    def test_module_level(self, testdir):
        testdir.makepyfile(
            test_a="""
                            import time
                            def test_a():
                                time.sleep(0.5)
                        """
        )
        testdir.makepyfile(
            test_b="""
                            import time
                            def test_b():
                                time.sleep(0.1)
                        """
        )

        testdir.runpytest_inprocess(
            "--testmon",
        )
        a = testdir.makepyfile(
            test_a="""
                            import time
                            def test_a():
                                a=1
                        """
        )
        b = testdir.makepyfile(
            test_b="""
                            import time
                            def test_b():
                                b=1
                        """
        )
        a.setmtime(1424880935)
        b.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-nocollect")
        result.stdout.fnmatch_lines(
            [
                "test_b.py*",
                "test_a.py*",
            ]
        )

    def test_class_level(self, testdir):
        testdir.makepyfile(
            test_m="""
                import time
                class TestA:
                    def test_a(self):
                        time.sleep(0.5)

                class TestB:
                    def test_b(self):
                        time.sleep(0.1)
            """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        m = testdir.makepyfile(
            test_m="""
                            import time
                            class TestA:
                                def test_a(self):
                                    a=1

                            class TestB:
                                def test_b(self):
                                    b=1
                        """
        )
        m.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-nocollect", "-v")
        result.stdout.fnmatch_lines(
            [
                "*TestB*",
                "*TestA*",
            ]
        )

    def test_node_level(self, testdir):
        testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                    time.sleep(0.1)

                def test_b():
                    pass
            """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        m = testdir.makepyfile(
            test_m="""
                def test_a():
                    a=1

                def test_b():
                    b=1
            """
        )
        m.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-nocollect", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_b*",
                "*test_a*",
            ]
        )

    def test_noselect_sorts(self, testdir):
        testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                    time.sleep(0.51)

                def test_b():
                    time.sleep(.34)

                def test_c():
                    time.sleep(.17)

                def test_d():
                    pass
            """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        m = testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                    time.sleep(0.511)

                def test_b():
                    time.sleep(.341)

                def test_c():
                    time.sleep(.17)

                def test_d():
                    pass
            """
        )
        m.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-noselect", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_b*",
                "*test_a*",
                "*test_d*",
                "*test_c*",
            ]
        )

    def test_noselect_ignore_collect(self, testdir):
        testdir.makepyfile(
            test_m1="""
                import time
                def test_a():
                    time.sleep(0.09)
            """,
            test_m2="""
                def test_b():
                    pass
            """,
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )
        m = testdir.makepyfile(
            test_m1="""
                import time
                def test_a():
                    time.sleep(0.091)
            """,
        )
        m.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-noselect", "-v")
        result.stdout.fnmatch_lines(
            [
                "*test_a*",
                "*test_b*",
            ]
        )

    def test_report_failed_stable_last(self, testdir):
        testdir.makepyfile(
            test_m="""
                           def test_a():
                               assert False

                           def test_b():
                               b = 1
                       """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )

        m = testdir.makepyfile(
            test_m="""
                           def test_a():
                               assert False

                           def test_b():
                               b = 2
                       """
        )
        m.setmtime(1424880935)
        result = testdir.runpytest_inprocess("--testmon-nocollect", "-v")
        result.stdout.fnmatch_lines(["*test_a FAILED*"])

    def test_interrupted2(self, testdir):
        testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                   time.sleep(0.01)

                def test_b():
                   time.sleep(0.10)

                def test_c():
                   time.sleep(0.2)
           """
        )
        testdir.runpytest_inprocess(
            "--testmon",
        )

        testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                   time.sleep(0.011)

                def test_b():
                   raise KeyboardInterrupt

                def test_c():
                   time.sleep(0.201)
           """
        )

        testdir.runpytest_subprocess("--testmon", "-v", "--full-trace")

        testdir.makepyfile(
            test_m="""
                import time
                def test_a():
                   time.sleep(0.011)

                def test_b():
                   time.sleep(0.102)

                def test_c():
                   time.sleep(0.202)
           """
        )
        result = testdir.runpytest_inprocess("--testmon", "-v")

        result.stdout.no_fnmatch_line("*test_a PASSED*")

        result.stdout.fnmatch_lines(
            [
                "*test_b PASSED*",
                "*test_c PASSED*",
            ]
        )

    def test_new_env(self, local_remote):
        local_remote.makepyfile(
            test_a="""
            def test_true():
                assert True
                """
        )

        result = local_remote.runpytest_inprocess("--testmon")
        result.assert_outcomes(passed=1)
        result = local_remote.runpytest_inprocess("--testmon", "--testmon-env=other")
        result.assert_outcomes(passed=1)


# The block of this function, whatever is around it in the file.
TEST_1_PRINTS_1928 = Module("def test_1():\n    print(1928)\n").blocks[0].crc


class TestPlusCov:
    @pytest.mark.skipif(
        "cov" not in os.environ.get("TOX_ENV_NAME", "cov"),
        reason="requires pytest-cov in TOX",
    )
    def test_simple(self, testdir):
        testdir.makepyfile(
            test_a="""\
        import os
        import pytest_cov
        def test_1():
            print(1928)
        """
        )
        result = testdir.runpytest_subprocess(
            "-v", "--testmon", "--cov=.", "-s", "--cov-report", "term-missing"
        )
        with CoreTestmonData("") as td:
            result.stdout.fnmatch_lines(["*test_a.py       4      0   100%*"])
            checksums = [
                checksum
                for (blob,) in td.db.con.execute("select checksums from fp")
                for checksum in blob_to_checksums(blob)
            ]
            assert TEST_1_PRINTS_1928 in checksums

    @pytest.mark.skipif(
        "cov" not in os.environ.get("TOX_ENV_NAME", "cov"),
        reason="requires pytest-cov in TOX",
    )
    def test_omit_hit(self, testdir):
        rc = testdir.maketxtfile(
            rc="""
                [run]
                omit = test_a.py
                """
        )
        testdir.makepyfile(
            test_a="""
               import os
               import pytest_cov
               def test_1():
                   print(1928)
                   """,
            test_b="""
               pass
            """,
        )

        result = testdir.runpytest_subprocess(
            "-v", "--cov=.", f"--cov-config={rc}", "-s", "--testmon"
        )
        result.stdout.no_fnmatch_line("test_a.py **")
        result.stdout.fnmatch_lines(["TOTAL           1      0   100%"])
        with CoreTestmonData("") as td:
            checksums = [
                checksum
                for (blob,) in td.db.con.execute("select checksums from fp")
                for checksum in blob_to_checksums(blob)
            ]
            assert TEST_1_PRINTS_1928 in checksums

    @pytest.mark.skipif(
        "cov" not in os.environ.get("TOX_ENV_NAME", "cov"),
        reason="requires pytest-cov in TOX",
    )
    def test_src(self, testdir):
        testdir.mkpydir("src")

        testdir.makepyfile(
            test_b="""
                    import os
                    import pytest_cov
                    def test_1():
                        print(1928)
        """
        )

        result = testdir.runpytest_subprocess(
            "-v",
            "--testmon",
            "--cov=src",
            "-s",
        )
        result.stdout.fnmatch_lines(["src/__init__.py       0      0   100%*"])
        result.stdout.fnmatch_lines(["TOTAL                 0      0   100%*"])

        with CoreTestmonData("") as td:
            checksums = [
                checksum
                for (blob,) in td.db.con.execute("select checksums from fp")
                for checksum in blob_to_checksums(blob)
            ]
            assert TEST_1_PRINTS_1928 in checksums


class TestXdist(object):
    @pytest.mark.skipif(
        "xdist" not in os.environ.get("TOX_ENV_NAME", "xdist"),
        reason="requires pytest-xdist in TOX",
    )
    def test_xdist_4(self, testdir):
        testdir.makepyfile(
            test_a="""
            import pytest
            @pytest.mark.parametrize("a", [
                                    ("test0", ),
                                    ("test1", ),
                                    ("test2", ),
                                    ("test3", )
            ])
            def test_0(a):
                1

            @pytest.mark.parametrize("a", [
                                    ("test0", ),
                                    ("test1", ),
                                    ("test2", ),
                                    ("test3", )
            ])
            def test_1(a):
                print(a)
            """
        )

        testdir.runpytest_inprocess(
            "test_a.py::test_0", "--testmon", "-v", "-n 4"
        )  # xdist is supposed to not work for some people. But here it does.
        time.sleep(0.1)
        result = testdir.runpytest_inprocess("test_a.py", "--testmon", "-n 4", "-v")
        result.stdout.fnmatch_lines(["testmon:*", "*PASSED test_a.py::test_1[a0*"])

    @pytest.mark.skipif(
        "xdist" not in os.environ.get("TOX_ENV_NAME", "xdist"),
        reason="requires pytest-xdist in TOX",
    )
    def test_parallelistm_status_single(self, testdir):
        testdir.makeconftest(
            """
            from testmon.pytest_testmon import get_running_as
            def pytest_configure(config):
                assert get_running_as(config) == 'single'
        """
        )
        testdir.makepyfile(
            test_a="""
            from testmon.pytest_testmon import get_running_as
            def test_1(request):
                assert get_running_as(request.config) == 'single'
            """
        )

        result = testdir.runpytest_inprocess("--testmon")
        assert result.ret == 0

    @pytest.mark.skipif(
        "xdist" not in os.environ.get("TOX_ENV_NAME", "xdist"),
        reason="requires pytest-xdist in TOX",
    )
    def test_parallelistm_status_worker(self, testdir):
        testdir.makepyfile(
            test_a="""
            from testmon.pytest_testmon import get_running_as
            def test_1(request):
                assert get_running_as(request.config) == "worker"
            """
        )
        result = testdir.runpytest_inprocess("--testmon", "-n1")
        assert result.ret == 0


class TestForcedFlag(object):
    def test_fresh_run(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_1():
                assert 1==1

            def test_2():
                assert 1==1
            """
        )
        testdir.runpytest_inprocess("--testmon")
        with CoreTestmonData("") as testmon_data:
            assert (
                2
                == testmon_data.db.con.execute(
                    "SELECT count(*) FROM test WHERE forced IS NOT NULL"
                ).fetchone()[0]
            )

    def test_one_changed(self, testdir):
        testdir.makepyfile(
            test_a="""
            def test_1():
                assert 1==1

            def test_2():
                assert 1==1
            """
        )
        testdir.runpytest_inprocess("--testmon")
        testdir.makepyfile(
            test_a="""
            def test_1():
                assert 1==1

            def test_2():
                assert 2==2
            """
        )
        testdir.runpytest_inprocess("--testmon")
        with CoreTestmonData("") as testmon_data:
            assert (
                testmon_data.db.con.execute(
                    "SELECT count(*) FROM test WHERE forced IS NULL AND name != '::<collected>'"
                ).fetchone()[0]
                == 1
            )
            assert (
                testmon_data.db.con.execute(
                    "SELECT count(*) FROM test WHERE forced == 0 AND name != '::<collected>'"
                ).fetchone()[0]
                == 1
            )
            assert (
                testmon_data.db.con.execute(
                    "SELECT count(*) FROM test WHERE forced == 1 AND name != '::<collected>'"
                ).fetchone()[0]
                == 0
            )


class TestStats:
    def test_savings_tests(self, testdir):
        testdir.makepyfile(
            test_a="""
                    def test_1():
                        pass
                   """
        )
        testdir.runpytest_subprocess("--testmon")
        with CoreTestmonData.for_local_run(
            testdir.tmpdir.strpath,
            system_packages=get_system_packages(),
            python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        ) as td:
            assert td.db.fetch_attribute(attribute="tests_all") == 1
            assert td.db.fetch_attribute(attribute="tests_saved") == 0
            testdir.runpytest_subprocess("--testmon")
            assert td.db.fetch_attribute(attribute="tests_saved") == 1
            assert td.db.fetch_attribute(attribute="tests_all") == 2

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows platform")
    def test_savings_time(self, testdir):
        testdir.makepyfile(
            test_a="""
                    def test_1():
                        pass
                   """
        )
        testdir.runpytest_subprocess("--testmon")
        with CoreTestmonData.for_local_run(
            testdir.tmpdir.strpath,
            system_packages=get_system_packages(),
            python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        ) as td:
            assert td.db.fetch_attribute(attribute="time_saved") == 0
            assert td.db.fetch_attribute(attribute="time_all") > 0
            testdir.runpytest_subprocess("--testmon")
            assert td.db.fetch_attribute(attribute="time_saved") > 0
