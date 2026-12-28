import os
import sqlite3
import time
import pytest
from coverage import Coverage
import textwrap

from array import array
from inspect import getframeinfo, currentframe

from testmon.common import git_path, git_current_branch, git_current_head
from testmon.process_code import (
    Module,
    create_fingerprint_source,
    checksums_to_blob,
    methods_to_checksums,
    bytes_to_string_and_fsha,
)
from testmon.testmon_core import (
    TestmonData as CoreTestmonData,
    SourceTree,
    CHECKUMS_ARRAY_TYPE,
    is_python_file,
    TestmonCollector as CoreTestmon,
    collect_mhashes,
)
from testmon import stores, testmon_core
from testmon.process_code import blob_to_checksums

pytest_plugins = ("pytester",)

FINGERPRINT0 = create_fingerprint_source("", {1})
FINGERPRINT1 = create_fingerprint_source("FINGERPRINT1", {1})

FPF1 = sorted(create_fingerprint_source("F1", {1}))  # sorted, as they are stored
FPFA = sorted(create_fingerprint_source("FA", {1}))
FPFA2 = sorted(create_fingerprint_source("FA2", {2}))


class CoreTestmonDataForTest(CoreTestmonData):
    def __init__(self, database=None, environment=None, system_packages=None, **kwargs):
        # Use the classmethod to create and initialize
        instance = CoreTestmonData.for_local_run(
            rootdir="",
            database=database,
            environment=environment,
            system_packages=system_packages,
            **kwargs,
        )
        # Copy all attributes to self
        self.__dict__.update(instance.__dict__)

    def create_report(
        self, phases_count, duration, node_name, node_module, node_class=None
    ):
        name = "".join(
            [
                node_module,
                "::",
                f"{node_class}::{node_name}" if node_class else node_name,
            ]
        )

        self.write_fixture(name, {node_module: FINGERPRINT0}, False, duration)

    def write_fixture(self, node, files, failed=False, duration=0.1):
        records = []
        for filename in files:
            records.append(
                {
                    "method_checksums": files[filename],
                    "filename": filename,
                    "mtime": 1.0,
                    "fsha": "100",
                }
            )
            self.source_tree.cache[filename] = Module(
                source_code="FINGERPRINT1", fs_fsha="100", mtime=1.0
            )
        self.save_test_execution_file_fps(
            {node: {"deps": records, "failed": failed, "duration": duration}}
        )
        self.all_files = self.db.filenames(self.exec_id)


def stored_fingerprints(db, exec_id):
    """{test name: {filename: checksums}} as stored for the environment."""
    fps = {
        fp_id: (filename, blob_to_checksums(checksums))
        for fp_id, filename, checksums in db.con.execute(
            "SELECT fp.id, f.path, fp.checksums FROM fp JOIN file f ON f.id = fp.file_id"
        )
    }
    result = {}
    for test_name, deps in db.con.execute(
        """
        SELECT f.path || t.name, t.deps FROM test t JOIN file f ON f.id = t.file_id
        WHERE t.environment_id = ?
        """,
        [exec_id],
    ):
        fp_ids = array("I")
        fp_ids.frombytes(deps or b"")
        result[test_name] = dict(fps[fp_id] for fp_id in fp_ids)
    return result


@pytest.fixture
def tmdata(testdir):
    with CoreTestmonDataForTest(system_packages="default") as tmdata:
        yield tmdata


@pytest.fixture
def git_repo(testdir):
    testdir.run("git", "init", ".")
    testdir.run("git", "config", "user.name", "Test .git")
    testdir.run("git", "config", "user.email", "test@git.com")
    testdir.run("git", "config", "init.defaultBranch", "main")
    testdir.makepyfile(testfile="'''Test content'''")
    testdir.run("git", "add", ".")
    testdir.run("git", "commit", "-m", "Test commit")


class TestMisc(object):
    def test_is_python_file(self):
        assert is_python_file("/dir/file.py")
        assert is_python_file("f.py")
        assert not is_python_file("/notpy/file.p")

    def test_sqlite_assumption(self):
        assert array(CHECKUMS_ARRAY_TYPE).itemsize == 4

        checksums = methods_to_checksums(["1", "2"])

        blob = checksums_to_blob(checksums)

        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE a (c BLOB)")
        con.execute("INSERT INTO a VALUES (?)", [blob])

        cursor = con.execute("SELECT c FROM A")
        assert blob == cursor.fetchone()[0]

        cursor = con.execute("SELECT length(c) FROM A")
        assert cursor.fetchone()[0] == len(checksums) * 4
        con.close()

    def test_sqlite_assumption_foreign_key(self, tmdata):
        def test_count():
            return tmdata.db.con.execute("SELECT count(*) FROM test").fetchone()[0]

        def record(source):
            return {
                "filename": "test_a.py",
                "method_checksums": create_fingerprint_source(source, {1}),
                "mtime": None,
                "fsha": bytes_to_string_and_fsha(source.encode())[1],
            }

        for test_name, source in [
            ("test_a.py::n1", ""),
            ("test_a.py::n2", "FINGERPRINT1"),
            ("test_a.py::n1", ""),  # recorded again: replaces its row
        ]:
            tmdata.db.insert_test_file_fps(
                {test_name: {"deps": [record(source)], "failed": False, "duration": 0}},
                exec_id=tmdata.exec_id,
            )
        assert test_count() == 2

        with tmdata.db.con as con:
            con.execute("DELETE FROM environment")
        assert test_count() == 0

    def test_git_utilities(self, testdir, git_repo):
        assert git_path()
        assert git_current_head()
        assert git_current_branch()
        # let's go deeper
        cwd = os.getcwd()
        testdir.mkdir("subdir")
        os.chdir("subdir")  # testdir.chdir doesn't change dir
        assert cwd != os.getcwd()
        assert git_path() == str(testdir.tmpdir / ".git")

    def test_failed_git_utilities(self, testdir):
        assert git_path() == None
        assert git_current_branch() == None
        assert git_current_head() == None


class TestTestmonRecursive:
    @pytest.fixture
    def parent_testmon(self, testdir):
        parent_testmon = CoreTestmon(rootdir="parent_rootdir")
        yield parent_testmon
        parent_testmon.close()

    def test_filter_excluded_cov_data(self, testdir, parent_testmon):
        p = testdir.mkdir("child_rootdir").join("a.py")
        p.write("pass")

        parent_testmon.start_testmon("1")

        testmon = CoreTestmon(rootdir="child_rootdir")
        testmon.setup_coverage()
        testmon.start_testmon("2")
        testdir.inline_run("child_rootdir/a.py")
        assert testmon.cov.get_data().measured_files()
        testmon.close()

        parent_testmon.discard_current()
        # Under testmon's own tracking the parent also holds the lines of the outer run.
        assert not [
            file
            for file in parent_testmon.cov.get_data().measured_files()
            if "child_rootdir" in file
        ]

    def test_child_measures_for_the_parent(self, testdir):
        # testmon's own suite: a session started by a test takes over the measuring. What it
        # sees of the parent's files belongs to the parent's test, and to none of its own.
        parent_dir = testdir.mkdir("parent_rootdir")
        parent_dir.join("selftrack_parent_dep.py").write(
            "def f(x):\n    return x + 1\ndef h(x):\n    return x + 2\n"
        )
        child_dir = testdir.mkdir("child_rootdir")
        child_dir.join("selftrack_child_dep.py").write("def g(x):\n    return x + 1\n")
        testdir.syspathinsert(parent_dir)
        testdir.syspathinsert(child_dir)
        import selftrack_child_dep  # pylint: disable=import-error,import-outside-toplevel
        import selftrack_parent_dep  # pylint: disable=import-error,import-outside-toplevel

        parent = CoreTestmon(rootdir=str(parent_dir))
        parent.start_testmon("outer")
        child = CoreTestmon(rootdir=str(child_dir))
        child.start_testmon("inner")
        selftrack_parent_dep.f(1)
        selftrack_child_dep.g(1)
        inner = child.get_batch_coverage_data()
        selftrack_parent_dep.h(1)  # after the child's last batch
        child.close()
        outer = parent.get_batch_coverage_data()
        parent.close()

        # Besides the dependency, each test has an entry for its "home file", its own name here.
        assert inner == {"inner": {"inner": {1}, "selftrack_child_dep.py": {2}}}
        assert outer == {"outer": {"outer": {1}, "selftrack_parent_dep.py": {2, 4}}}

    def test_child_measures_for_a_coverage_of_another_package(self, testdir):
        # The selector of testmon's own suite is a testmon installed under another name: its
        # coverage is not on this package's stack, only on coverage.py's.
        parent_dir = testdir.mkdir("parent_rootdir")
        parent_dir.join("selftrack_foreign_dep.py").write(
            "def f(x):\n    return x + 1\ndef h(x):\n    return x + 2\n"
        )
        child_dir = testdir.mkdir("child_rootdir")
        testdir.syspathinsert(parent_dir)
        import selftrack_foreign_dep  # pylint: disable=import-error,import-outside-toplevel

        foreign = Coverage(
            data_file=None, config_file=False, include=[str(parent_dir.join("*"))]
        )
        foreign.set_option("run:core", "ctrace")
        foreign._warn_no_data = False  # its lines come from the child
        foreign.start()
        try:
            child = CoreTestmon(rootdir=str(child_dir))
            child.start_testmon("inner")
            selftrack_foreign_dep.f(1)
            inner = child.get_batch_coverage_data()
            selftrack_foreign_dep.h(1)  # after the child's last batch
            child.close()
        finally:
            foreign.stop()

        assert inner == {"inner": {"inner": {1}}}
        measured = foreign.get_data()
        assert measured.lines(str(parent_dir.join("selftrack_foreign_dep.py"))) == [
            2,
            4,
        ]

    def test_shared_line_recorded_for_every_test_in_batch(self, testdir):
        # coverage's sys.monitoring core (its default on CPython 3.14+) records a
        # line only for the first dynamic context that executes it. testmon must
        # pick a core where every test of a batch gets its lines.
        testdir.makepyfile(shared_dep="def f(x):\n    return x + 1\n")
        testdir.syspathinsert()
        import shared_dep  # pylint: disable=import-error,import-outside-toplevel

        testmon = CoreTestmon(rootdir=str(testdir.tmpdir))
        testmon.setup_coverage()
        testmon.start_testmon("1", next_test_name="2")
        shared_dep.f(1)
        assert testmon.get_batch_coverage_data() == {}
        testmon.start_testmon("2", next_test_name=None)
        shared_dep.f(2)
        nodes_files_lines = testmon.get_batch_coverage_data()
        testmon.close()

        assert nodes_files_lines["1"]["shared_dep.py"] == {2}
        assert nodes_files_lines["2"]["shared_dep.py"] == {2}

    def test_easy(self, testdir):
        testdir.makepyfile(
            test_a="""
            import os
            from testmon.testmon_core import TestmonCollector as CoreTestmon

            def one():
                return getframeinfo(currentframe()).lineno

            def two():
                return getframeinfo(currentframe()).lineno

            from inspect import getframeinfo, currentframe

            def test_1():
                relpath = os.path.relpath(__file__).replace(os.sep, "/")

                def nested():
                    nested_testmon = CoreTestmon("")
                    nested_testmon.setup_coverage()
                    nested_testmon.start_testmon("1")
                    one()
                    nested_coverage = nested_testmon.get_batch_coverage_data()["1"][relpath]
                    nested_testmon.close()
                    assert {one()} == nested_coverage
                    assert one() in testmon.cov.get_data().lines(__file__)
                    two()
                    return nested_coverage

                testmon = CoreTestmon("")
                testmon.setup_coverage(subprocess=False)
                testmon.start_testmon(
                    "2"
                )  # coverage really starts only after a method call or return
                nested_coverage = nested()

                testmon.cov.get_data().set_query_contexts(None)
                this_coverage = testmon.cov.get_data().lines(os.path.abspath(__file__))
                assert nested_coverage == {one()}, f"nested_coverage={nested_coverage}"
                assert (
                    one() in this_coverage and two() in this_coverage
                       ), f"this_coverage={this_coverage}"
                testmon.close()
                """
        )
        result = testdir.runpytest_inprocess("")
        result.assert_outcomes(passed=1)


class TestData:
    def test_read_nonexistent(self, testdir):
        with CoreTestmonData.for_local_run("", environment="V2") as td:
            assert td.db.fetch_attribute("1") is None

    def test_write_read_attribute(self, testdir):
        with CoreTestmonData.for_local_run("", environment="V1") as td:
            td.db.write_attribute("1", {"a": 1})
            with CoreTestmonData.for_local_run("", environment="V1") as td2:
                assert td2.db.fetch_attribute("1") == {"a": 1}

    def test_write_read_nodedata(self, tmdata):
        tmdata.write_fixture("test_a.py::n1", {"test_a.py": FINGERPRINT1})
        assert tmdata.all_tests == {
            "test_a.py::n1": {"duration": 0.1, "failed": 0, "forced": None}
        }
        assert tmdata.all_files == ["test_a.py"]

    def test_write_and_clean_tests_simultaneously(self, tmdata):
        tmdata.write_fixture("test_a.py::n1", {"test_a.py": FINGERPRINT1})
        with CoreTestmonDataForTest(system_packages="default") as tmdata2:
            tmdata2.determine_stable()
            tmdata2.sync_db_fs_tests(retain=set())
            tmdata2.db.finish_execution(tmdata.exec_id)
            tmdata.write_fixture("test_a.py::n2", {"test_a.py": FINGERPRINT1})

    def test_garbage_retain_stable(self, tmdata):
        tmdata.write_fixture("test_1.py::test_1", {"test_1.py": FINGERPRINT1})
        tmdata.determine_stable()

        tmdata.sync_db_fs_tests(retain=set())
        assert set(tmdata.all_tests) == {"test_1.py::test_1"}

    def test_write_data2(self, tmdata):
        tmdata.determine_stable()

        node_data = {
            "test_1.py::test_1": {
                "test_1.py": FPF1,
                "a.py": FPFA,
            },
            "test_1.py::test_2": {
                "test_1.py": FPF1,
                "a.py": FPFA2,
            },
            "test_1.py::test_3": {"a.py": FPFA},
        }

        tmdata.sync_db_fs_tests(set(node_data.keys()))
        for node, files in node_data.items():
            tmdata.write_fixture(node, files)

        assert stored_fingerprints(tmdata.db, tmdata.exec_id) == node_data

        change = {
            "test_1.py::test_1": {
                "a.py": FPFA2,
                "test_1.py": FPF1,
            }
        }

        node_data.update(change)
        tmdata.write_fixture(
            "test_1.py::test_1",
            {
                "a.py": FPFA2,
                "test_1.py": FPF1,
            },
        )

        assert stored_fingerprints(tmdata.db, tmdata.exec_id) == node_data

    def test_collect_garbage(self, tmdata):
        tmdata = tmdata
        tmdata.write_fixture("test_1", {"test_1.py": FINGERPRINT1})

        tmdata.source_tree.cache["test_1.py"] = Module(source_code="")
        tmdata.source_tree.cache["test_1.py"].mtime = 1100.0
        tmdata.source_tree.cache["test_1.py"].fs_fsha = "600"
        tmdata.source_tree.cache["test_1.py"].fingerprint = "FINGERPRINT2"

        tmdata.determine_stable()
        assert set(tmdata.all_tests)
        tmdata.sync_db_fs_tests(retain=set())
        tmdata.close_connection()

        with CoreTestmonData.for_local_run("") as td2:
            td2.determine_stable()
            assert set(td2.all_tests) == set()

    def test_remove_unused_fingerprints(self, tmdata):
        tmdata.write_fixture("n1", {"test_a.py": FINGERPRINT1})

        tmdata.source_tree.cache["test_a.py"] = None
        tmdata.determine_stable()

        tmdata.sync_db_fs_tests(set())
        tmdata.db.finish_execution(tmdata.exec_id)

        c = tmdata.db.con
        assert c.execute("SELECT * FROM fp").fetchall() == []
        assert c.execute("SELECT * FROM file").fetchall() == []

    def test_nodes_classes_modules_durations(self, tmdata: CoreTestmonDataForTest):
        tmdata.create_report(2, 3, "test_a1", "tests.py", "TestA")
        tmdata.create_report(1, 4, "test_a2", "tests.py", "TestA")
        tmdata.create_report(1, 5, "test_b1", "tests.py", "TestB")

        avg_durations = tmdata.avg_durations
        print(avg_durations)
        assert avg_durations["tests.py::TestA::test_a1"] == 3
        assert avg_durations["tests.py::TestA::test_a2"] == 4
        assert avg_durations["tests.py::TestB::test_b1"] == 5
        assert avg_durations["TestA"] == 3.5
        assert avg_durations["TestB"] == 5
        assert avg_durations["tests.py"] == 4

    def test_environment_same(self, testdir):
        # same environment -> same execution id
        environemnt_name = "default"
        system_packages = "first_package 1.0.0, second_package 2.0.1, third_package 3.0 fourth_package 4"
        python_version = "3.11"
        with CoreTestmonData.for_local_run(
            "",
            environment=environemnt_name,
            system_packages=system_packages,
            python_version=python_version,
        ) as td:
            with CoreTestmonData.for_local_run(
                "",
                environment=environemnt_name,
                system_packages=system_packages,
                python_version=python_version,
            ) as td2:
                assert td.exec_id == td2.exec_id

    def test_environment_diff_name(self, testdir):
        # environment differs in name -> different execution id
        environemnt_name = "default"
        environemnt_name2 = "default2"
        system_packages = "first_package 1.0.0, second_package 2.0.0"
        python_version = "3.11"
        with CoreTestmonData.for_local_run(
            "",
            environment=environemnt_name,
            system_packages=system_packages,
            python_version=python_version,
        ) as td:
            with CoreTestmonData.for_local_run(
                "",
                environment=environemnt_name2,
                system_packages=system_packages,
                python_version=python_version,
            ) as td2:
                assert td.exec_id != td2.exec_id

    def test_fingerprint_versions_can_write_concurrently(self, testdir, monkeypatch):
        with CoreTestmonData.for_local_run("") as first:
            monkeypatch.setattr(
                testmon_core,
                "FINGERPRINT_VERSION",
                testmon_core.FINGERPRINT_VERSION + 1,
            )
            with CoreTestmonData.for_local_run("") as second:
                assert first.exec_id != second.exec_id
                first.sync_db_fs_tests({"test_a.py::test_first"})
                second.sync_db_fs_tests({"test_b.py::test_second"})
            assert set(first.all_tests) == {"test_a.py::test_first"}

    def test_environment_same_packages(self, testdir):
        # environment differs in system_packages -> different execution id
        environemnt_name = "default"
        system_packages = "first_package 1.0.0, second_package 2.0, third_package 3"
        system_packages2 = "first_package 1.0.1, second_package 2.0, third_package 3"
        python_version = "3.11"
        with CoreTestmonData.for_local_run(
            "",
            environment=environemnt_name,
            system_packages=system_packages,
            python_version=python_version,
        ) as td:
            with CoreTestmonData.for_local_run(
                "",
                environment=environemnt_name,
                system_packages=system_packages2,
                python_version=python_version,
            ) as td2:
                assert td.exec_id == td2.exec_id

    def test_environment_diff_packages(self, testdir):
        # environment differs in system_packages -> different execution id
        environemnt_name = "default"
        system_packages = "first_package 1.0.0, second_package 2.0, third_package 3"
        system_packages2 = "first_package 1.1.0, second_package 2.0, third_package 3"
        python_version = "3.11"
        with CoreTestmonData.for_local_run(
            "",
            environment=environemnt_name,
            system_packages=system_packages,
            python_version=python_version,
        ) as td:
            with CoreTestmonData.for_local_run(
                "",
                environment=environemnt_name,
                system_packages=system_packages2,
                python_version=python_version,
            ) as td2:
                assert td.exec_id != td2.exec_id

    def test_environment_diff_pyversion(self, testdir):
        # environment differs in python_version -> different execution id
        environemnt_name = "default"
        system_packages = "first_package 1.0.0, second_package 2.0.0"
        python_version = "3.11"
        python_version2 = "3.7"

        with CoreTestmonData.for_local_run(
            "",
            environment=environemnt_name,
            system_packages=system_packages,
            python_version=python_version,
        ) as td:
            with CoreTestmonData.for_local_run(
                "",
                environment=environemnt_name,
                system_packages=system_packages,
                python_version=python_version2,
            ) as td2:
                assert td.exec_id != td2.exec_id


def one():
    return getframeinfo(currentframe()).lineno


def two():
    return getframeinfo(currentframe()).lineno


class TestSourceTree:
    def test_get_file(self, testdir):
        sc = """\
                def test_a():
                    return 0
                    """
        a_py = testdir.makepyfile(a=sc)
        file_system = SourceTree(rootdir=testdir.tmpdir.strpath)
        module = file_system.get_file("a.py")
        assert module.mtime == a_py.mtime()
        assert module._source_code == textwrap.dedent(sc)

    def test_nonexistent_file(self, testdir):
        file_system = SourceTree(rootdir=testdir.tmpdir.strpath)
        assert file_system.get_file("jdslkajfnoweijflaohdnoviwn.py") is None

    def test_empty_file(self, testdir):
        file_system = SourceTree(rootdir=testdir.tmpdir.strpath)
        testdir.makepyfile(__init__="")
        module = file_system.get_file("__init__.py")
        assert module._source_code == ""

    def test_fsha_is_of_the_content_read(self, testdir, git_repo):
        module = SourceTree(rootdir=testdir.tmpdir.strpath).get_file("testfile.py")
        from_git = module.fs_fsha
        assert module._source_code is None  # git has its fsha: no need to read it yet

        changed = testdir.makepyfile(testfile="CHANGED = 'since git was asked'")
        source, fsha = bytes_to_string_and_fsha(changed.read_binary())

        assert module.method_checksums == Module(source_code=source).method_checksums
        assert module.fs_fsha == fsha != from_git

    def test_fsha_from_git_is_kept_for_the_same_content(self, testdir, git_repo):
        # git has the hash of the bytes as they are: with \r\n, which testmon's own hash
        # of a file leaves out.
        testdir.tmpdir.join("crlf.py").write_binary(b"a = 1\r\n")
        testdir.run("git", "-c", "core.autocrlf=false", "add", "crlf.py")
        module = SourceTree(rootdir=testdir.tmpdir.strpath).get_file("crlf.py")
        from_git = module.fs_fsha

        assert module.source_code == "a = 1\n"
        assert module.fs_fsha == from_git

    @pytest.mark.parametrize("tracked", [False, True])
    def test_helper_edited_during_test(self, testdir, tracked):
        helper = testdir.makepyfile(helper="def value(): return 1")
        testdir.makepyfile(
            test_helper="""
            import os
            from pathlib import Path
            from helper import value

            def test_value():
                assert value() == 1
                path = Path("helper.py")
                old = path.stat()
                path.write_text("def value(): return 22")
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))

            def test_unrelated():
                pass
            """
        )
        if tracked:
            testdir.run("git", "init", "-q")
            testdir.run("git", "add", "helper.py")
        testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=2)
        assert "return 22" in helper.read()
        testdir.runpytest_subprocess("--testmon").assert_outcomes(failed=1, passed=0)

    @pytest.mark.parametrize("warm_git", [False, True])
    def test_helper_first_imported_inside_test(self, testdir, monkeypatch, warm_git):
        testdir.makepyfile(helper="def value(): return 1")
        testdir.makepyfile(
            test_lazy="""
            import os
            from pathlib import Path

            def test_lazy():
                from helper import value
                assert value() == 1
                if os.environ.get("EDIT_HELPER"):
                    path = Path("helper.py")
                    old = path.stat()
                    path.write_text("def value(): return 22")
                    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            """,
            test_other="def test_other(): pass",
        )
        if warm_git:
            testdir.run("git", "init", "-q")
            testdir.run("git", "add", "helper.py")
            testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=2)
        with monkeypatch.context() as env:
            env.setenv("EDIT_HELPER", "1")
            testdir.runpytest_subprocess("--testmon-noselect").assert_outcomes(passed=2)
        testdir.runpytest_subprocess("--testmon").assert_outcomes(failed=1, passed=0)

    @pytest.mark.parametrize("warm", [False, True])
    def test_helper_rewritten_before_first_import(self, testdir, monkeypatch, warm):
        # Merely seeing the import in the test source does not tell us which
        # version it executed. Do not credit a pass to the pre-import bytes.
        helper = testdir.makepyfile(helper="ANSWER = 0")
        if warm:
            testdir.makepyfile(
                test_first="import helper\ndef test_value(): assert helper.ANSWER == 0"
            )
            testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)
        testdir.makepyfile(
            test_first="""
            from pathlib import Path
            import os

            def test_value():
                if os.environ.get("REWRITE_HELPER"):
                    Path("helper.py").write_text("ANSWER = 42")
                from helper import ANSWER
                assert ANSWER == 42
            """
        )
        with monkeypatch.context() as env:
            env.setenv("REWRITE_HELPER", "1")
            testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)
        helper.write("ANSWER = 0")
        testdir.runpytest_subprocess("--testmon").assert_outcomes(failed=1)

    @pytest.mark.parametrize("via", ["service", "fixture", "worker"])
    def test_indirect_helper_edited(self, testdir, via):
        args = []
        if via == "worker":
            pytest.importorskip("xdist")
            args = ["-n", "2"]
        if via == "fixture":
            setup, argspec, call = "", "number", "number"
            testdir.makeconftest("""
                import pytest
                import helper
                @pytest.fixture
                def number(): return helper.value()
            """)
        else:
            setup, argspec, call = "from service import number", "", "number()"
            testdir.makepyfile(
                service="import helper\ndef number(): return helper.value()"
            )
        testdir.makepyfile(
            helper="def value(): return 1",
            test_indirect=f"""
                import os
                from pathlib import Path
                {setup}

                def test_value({argspec}):
                    assert {call} == 1
                    path = Path("helper.py")
                    old = path.stat()
                    path.write_text("def value(): return 22")
                    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            """,
            test_other="def test_other(): pass",
        )
        testdir.runpytest_subprocess("--testmon", *args).assert_outcomes(passed=2)
        testdir.runpytest_subprocess("--testmon").assert_outcomes(failed=1, passed=0)

    @pytest.mark.parametrize(
        "module, statement",
        [
            ("pkg/helper.py", "from pkg import helper"),
            ("tests/helper.py", "from . import helper"),
            ("pkg/__init__.py", "import pkg as helper"),
            ("src/pkg/helper.py", "from pkg import helper"),
        ],
    )
    def test_lazy_package_import(self, pytester, module, statement):
        pytester.makeini("[pytest]\npythonpath = src")
        path = pytester.path / module
        path.parent.mkdir(parents=True)
        (path.parent / "__init__.py").touch()
        path.write_text("def value(): return 1")
        folder = pytester.path / "tests"
        folder.mkdir(exist_ok=True)
        (folder / "__init__.py").touch()
        (folder / "test_lazy.py").write_text(
            textwrap.dedent(f"""
                import os
                from pathlib import Path
                def test_value():
                    {statement}
                    assert helper.value() == 1
                    path = Path({module!r})
                    old = path.stat()
                    path.write_text("def value(): return 22")
                    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            """)
        )
        pytester.runpytest_subprocess("--testmon").assert_outcomes(passed=1)
        pytester.runpytest_subprocess("--testmon").assert_outcomes(failed=1)

    @pytest.mark.parametrize("replacement", [None, "def bad("])
    def test_missing_import_blocks_do_not_hide_a_change(self, testdir, replacement):
        path = testdir.makepyfile(helper="VALUE = 1")
        with CoreTestmonDataForTest(system_packages="default") as data:
            data.determine_stable()
            tree = data.source_tree
            tree.versions = {}
            tree.remember("helper.py")
            if replacement is None:
                path.remove()
            else:
                path.write(replacement)

            node = "example.rst::example.rst"
            results, shared = data.get_tests_fingerprints(
                {node: {}}, {}, {node: ["helper.py"]}
            )
            assert results[node]["deps"] == (stores.unmatched_file("example.rst"),)
            assert not shared

    def test_helper_rechecked_in_later_batch(self, testdir):
        path = testdir.makepyfile(helper="def value(): return 1")
        with CoreTestmonDataForTest(system_packages="default") as data:
            data.determine_stable()
            tree = data.source_tree
            tree.versions = {}
            tree.remember("helper.py")
            node = "test_app.py::test_value"
            coverage = {node: {"helper.py": {1}}}
            first, _ = data.get_tests_fingerprints(coverage, {})
            assert first[node]["deps"][0]["fsha"]
            path.write("def value(): return 2")
            later, _ = data.get_tests_fingerprints(coverage, {})
            assert later[node]["deps"] == (stores.unmatched_file("test_app.py"),)

    @pytest.mark.parametrize("warm", [False, True])
    def test_git_helper_replaced_during_collection(self, testdir, warm):
        testdir.makepyfile(
            helper="def value(): return 1",
            test_app="from helper import value\ndef test_value(): assert value() == 1",
        )
        testdir.run("git", "init", "-q")
        testdir.run("git", "add", "helper.py", "test_app.py")
        if warm:
            testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)

        # A from-import can materialize the new bytes during dependency
        # analysis, after Python imported the old ones.
        testdir.makepyfile(
            test_app="""
                from pathlib import Path
                from helper import value
                if value() == 1:
                    Path("helper.py").write_text("def value(): return 22")
                def test_value(): assert 1 == value()
            """
        )
        testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)
        testdir.runpytest_subprocess("--testmon").assert_outcomes(failed=1)

    @pytest.mark.parametrize("worker", [False, True])
    def test_file_rewritten_during_execution(self, pytester, worker):
        args = []
        if worker:
            pytest.importorskip("xdist")
            args = ["-n", "2"]
        pytester.makepyfile(
            test_own="""
                from pathlib import Path
                def test_example():
                    Path(__file__).write_text("def test_example(): assert False")
            """
        )
        pytester.runpytest_subprocess("--testmon", *args).assert_outcomes(passed=1)
        pytester.runpytest_subprocess("--testmon").assert_outcomes(failed=1)

    def test_dynamic_import_with_future_timestamp_stabilizes(self, testdir):
        helper = testdir.makepyfile(helper="def value(): return 1")
        helper.setmtime(time.time() + 86400)
        testdir.makepyfile(
            test_dynamic="""
                from importlib import import_module
                def test_value():
                    assert import_module("helper").value() == 1
            """
        )
        testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)
        testdir.runpytest_subprocess("--testmon").assert_outcomes()

    def test_file_edited_while_the_run_starts(self, testdir, git_repo, monkeypatch):
        passing, failing = "def f():\n    return 1\n", "def f():\n    return 22\n"
        testdir.makepyfile(a=passing)
        testdir.makepyfile(
            test_a="import a\n\n\ndef test_a():\n    assert a.f() == 1\n"
        )
        testdir.run("git", "add", ".")
        testdir.runpytest_subprocess("--testmon").assert_outcomes(passed=1)

        testdir.makepyfile(a=failing)
        testdir.run("git", "add", ".")  # git has the fsha of the failing a.py

        def edited_after_git_was_asked(source_tree, filenames):
            testdir.makepyfile(a=passing)
            return collect_mhashes(source_tree, filenames)

        with monkeypatch.context() as patch:
            patch.setattr(stores, "collect_mhashes", edited_after_git_was_asked)
            with CoreTestmonData.for_local_run(testdir.tmpdir.strpath) as td:
                td.determine_stable()
                # Judged with what was read. That must not be kept as the verdict on
                # the a.py that git has.
                assert td.unstable_test_names == set()

        testdir.makepyfile(a=failing)
        with CoreTestmonData.for_local_run(testdir.tmpdir.strpath) as td:
            td.determine_stable()
            assert td.unstable_test_names == {"test_a.py::test_a"}
