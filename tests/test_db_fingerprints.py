"""testmon.db: which tests it selects after a history of runs, and what it keeps.

The project of these tests is a.py with the functions f and g; test_f executes f and
test_g executes g. The plugin's own part in the same histories (collection, deselection,
interrupted runs) is tested in test_testmon.py.
"""

import pytest

from testmon.db import DB
from testmon.process_code import Module, create_fingerprint

F_AND_G = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"
G_CHANGED = "def f():\n    return 1\n\n\ndef g():\n    return 3\n"
COMMENTED = "# a comment\n" + F_AND_G
LINE_OF = {"test_a.py::test_f": 2, "test_a.py::test_g": 6}
BOTH = sorted(LINE_OF)


def record(db, exec_id, test_name, source, line=None, filename="a.py"):
    """The test ran with `source` in `filename` and executed `line`; returns the fsha."""
    module = Module(source_code=source)
    line = line or LINE_OF[test_name] + source.count("\n") - F_AND_G.count("\n")
    db.insert_test_file_fps(
        {
            test_name: {
                "deps": [
                    {
                        "filename": filename,
                        "fsha": module.fs_fsha,
                        "method_checksums": create_fingerprint(module, {line}),
                    }
                ]
            }
        },
        exec_id,
    )
    return module.fs_fsha


def start_run(db, exec_id, source=None, filename="a.py"):
    """The start of a run with `source` in `filename`, or without the file.

    Returns (the files that had to be judged, the affected tests).
    """
    files_fshas, files_mhashes = {}, {filename: None}
    if source is not None:
        module = Module(source_code=source)
        files_fshas[filename] = module.fs_fsha
        files_mhashes[filename] = module.method_checksums
    unknown = db.fetch_unknown_files(files_fshas, exec_id)
    tests = db.determine_tests(exec_id, {name: files_mhashes[name] for name in unknown})
    return unknown, sorted(tests["affected"])


def count(db, table):
    return db.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def datafile(tmp_path):
    return str(tmp_path / ".testmondata")


@pytest.fixture
def db(datafile):
    with DB(datafile) as database:
        yield database


@pytest.fixture
def exec_id(db):
    return db.fetch_or_create_environment("default", "", "3")[0]


@pytest.fixture
def f_and_g(db, exec_id):
    """Both tests ran with a.py as F_AND_G, and the run finished."""
    for test_name in BOTH:
        record(db, exec_id, test_name, F_AND_G)
    db.finish_execution(exec_id)


@pytest.mark.usefixtures("f_and_g")
class TestFileChanges:
    def test_affected_test_runs(self, db, exec_id):
        assert start_run(db, exec_id, G_CHANGED) == (["a.py"], ["test_a.py::test_g"])
        record(db, exec_id, "test_a.py::test_g", G_CHANGED)
        db.finish_execution(exec_id)

        assert start_run(db, exec_id, G_CHANGED) == ([], [])

    def test_bytes_only(self, db, exec_id):
        assert start_run(db, exec_id, COMMENTED) == (["a.py"], [])
        assert start_run(db, exec_id, COMMENTED) == ([], [])

    def test_reverted(self, db, exec_id):
        start_run(db, exec_id, G_CHANGED)

        assert start_run(db, exec_id, F_AND_G) == (["a.py"], [])


@pytest.mark.usefixtures("f_and_g")
class TestDeletions:
    def test_deleted_file(self, db, exec_id):
        assert start_run(db, exec_id) == (["a.py"], BOTH)
        assert start_run(db, exec_id)[1] == BOTH

        assert start_run(db, exec_id, F_AND_G) == (["a.py"], [])

    def test_deleted_tests(self, db, exec_id):
        record(db, exec_id, "test_b.py::test_b", F_AND_G, line=2, filename="b.py")
        assert sorted(db.all_filenames()) == ["a.py", "b.py"]

        db.delete_test_executions(["test_b.py::test_b", "test_a.py::test_f"], exec_id)
        db.finish_execution(exec_id)

        assert list(db.all_test_executions(exec_id)) == ["test_a.py::test_g"]
        assert db.all_filenames() == ["a.py"]
        assert count(db, "fp") == 1
        assert count(db, "file") == 2  # a.py and test_a.py, the file of test_g

    def test_no_test_deleted(self, db, exec_id):
        db.delete_test_executions([], exec_id)  # the plugin's call when no test is gone
        db.delete_test_executions(["test_a.py::test_never_recorded"], exec_id)

        # finish_execution has nothing to look for: no pass over all tests.
        assert count(db, "metadata WHERE dataid LIKE '%unused_possible'") == 0


@pytest.mark.usefixtures("f_and_g")
class TestKilledRuns:
    """A run that was killed did not call finish_execution; the next one is another process."""

    def test_killed_before_the_affected_test_ran(self, db, exec_id, datafile):
        start_run(db, exec_id, G_CHANGED)

        # test_g stays affected, and a.py is not judged again.
        still_affected = ([], ["test_a.py::test_g"])
        with DB(datafile) as next_run:
            assert start_run(next_run, exec_id, G_CHANGED) == still_affected

    def test_killed_after_the_affected_test_ran(self, db, exec_id, datafile):
        start_run(db, exec_id, G_CHANGED)
        record(db, exec_id, "test_a.py::test_g", G_CHANGED)
        assert count(db, "fp") == 3  # with the one test_g had before

        with DB(datafile) as next_run:
            assert start_run(next_run, exec_id, G_CHANGED) == ([], [])
            next_run.finish_execution(
                exec_id
            )  # nothing ran, what the killed run left goes
            assert count(next_run, "fp") == 2


@pytest.mark.usefixtures("f_and_g")
class TestFilesChangingWhileTestsRun:
    """The run read a.py for test_f after it changed, so their fingerprints are of two versions."""

    def test_test_that_ran_before_the_change(self, db, exec_id):
        changed_fsha = record(db, exec_id, "test_a.py::test_f", G_CHANGED)
        db.finish_execution(exec_id)

        # test_g ran with the old g. Taking a.py as known in the new version would miss it.
        assert start_run(db, exec_id, G_CHANGED) == (["a.py"], ["test_a.py::test_g"])
        assert db.fetch_unknown_files({"a.py": changed_fsha}, exec_id) == []

    def test_file_deleted_afterwards(self, db, exec_id):
        record(db, exec_id, "test_a.py::test_f", G_CHANGED)
        db.finish_execution(exec_id)

        assert start_run(db, exec_id) == (["a.py"], BOTH)


@pytest.mark.usefixtures("f_and_g")
class TestConcurrentRuns:
    def test_other_run_judges_another_content_in_between(self, db, exec_id, datafile):
        start_run(db, exec_id, G_CHANGED)
        g_changed = Module(source_code=G_CHANGED).fs_fsha
        # For this run a.py is known, and test_g affected.
        assert db.fetch_unknown_files({"a.py": g_changed}, exec_id) == []
        with DB(datafile) as other_run:  # it sees a.py as it was before
            assert start_run(other_run, exec_id, F_AND_G) == (["a.py"], [])

        # What is stored now is not about this run's a.py, and the run has no checksums
        # to judge with: every test that depends on a.py is affected.
        assert sorted(db.determine_tests(exec_id, {})["affected"]) == BOTH


class TestModuleWithoutBlocks:
    """A file with a syntax error has no blocks and gives an empty fingerprint: any
    change of it affects its tests."""

    def test_comment_added(self, db, exec_id):
        broken = "def (:\n"
        commented = "# a comment\n" + broken
        record(db, exec_id, "test_e.py::test_e", broken, line=1, filename="broken.py")
        db.finish_execution(exec_id)

        changed = start_run(db, exec_id, commented, filename="broken.py")
        assert changed == (["broken.py"], ["test_e.py::test_e"])
        record(
            db, exec_id, "test_e.py::test_e", commented, line=1, filename="broken.py"
        )
        db.finish_execution(exec_id)

        assert start_run(db, exec_id, commented, filename="broken.py") == ([], [])


class TestEmptyModule:
    """A module without statements has a global block: a test depends on it, a comment
    changes nothing, the first code does."""

    def test_comment_and_code_added(self, db, exec_id):
        record(db, exec_id, "test_e.py::test_e", "", line=1, filename="empty.py")
        db.finish_execution(exec_id)

        changed = start_run(db, exec_id, "# a comment\n", filename="empty.py")
        assert changed == (["empty.py"], [])
        changed = start_run(db, exec_id, "import effect\n", filename="empty.py")
        assert changed == (["empty.py"], ["test_e.py::test_e"])


@pytest.mark.usefixtures("f_and_g")
class TestTwoEnvironments:
    """Each environment has its own fingerprints and judges for itself: the checksums of
    blocks come from the Python that parsed the file, and environments can differ in it."""

    @pytest.fixture
    def other(self, db):
        """An environment where test_g ran with a.py as F_AND_G too."""
        other = db.fetch_or_create_environment("other", "", "3")[0]
        record(db, other, "test_a.py::test_g", F_AND_G)
        db.finish_execution(other)
        return other

    def test_each_judges_for_itself(self, db, exec_id, other):
        start_run(db, exec_id, G_CHANGED)
        record(db, exec_id, "test_a.py::test_g", G_CHANGED)
        db.finish_execution(exec_id)

        assert start_run(db, exec_id, G_CHANGED) == ([], [])
        assert start_run(db, other, G_CHANGED) == (["a.py"], ["test_a.py::test_g"])

    def test_another_parser(self, db, exec_id, other):
        # The comment changes no block for the Python of the first environment...
        assert start_run(db, exec_id, COMMENTED) == (["a.py"], [])

        # ...and is, say, a syntax error for the Python of the other: no blocks.
        commented = Module(source_code=COMMENTED).fs_fsha
        assert db.fetch_unknown_files({"a.py": commented}, other) == ["a.py"]
        tests = db.determine_tests(other, {"a.py": []})
        assert tests["affected"] == ["test_a.py::test_g"]

    def test_replaced_by_a_change_of_packages(self, db, exec_id, other):
        new_exec_id, changed = db.fetch_or_create_environment("default", "new", "3")
        assert changed and new_exec_id != exec_id

        # Everything of the replaced environment is gone with it.
        assert db.all_test_executions(new_exec_id) == {}
        assert db.all_filenames(new_exec_id) == []
        assert list(db.all_test_executions(other)) == ["test_a.py::test_g"]
        assert count(db, "test") == count(db, "fp") == 1
        assert count(db, "file") == 2  # a.py and test_a.py of `other`


class TestWhatIsStored:
    def test_same_blocks_share_a_fingerprint(self, db, exec_id):
        record(db, exec_id, "test_a.py::test_f", F_AND_G)
        record(db, exec_id, "test_b.py::test_f", F_AND_G, line=2)
        record(db, exec_id, "test_c.py::test_f", COMMENTED, line=3)

        assert count(db, "fp") == 1

    def test_not_run_yet(self, db, exec_id):
        """As the plugin records a collected test before it runs: a dependency without fsha."""
        placeholder = {"filename": "test_a.py", "fsha": None, "method_checksums": [0]}
        db.insert_test_file_fps({"test_a.py::test_f": {"deps": [placeholder]}}, exec_id)

        assert start_run(db, exec_id) == ([], ["test_a.py::test_f"])
        assert db.filenames(exec_id) == ["test_a.py"]
        assert count(db, "fp") == 0

        record(db, exec_id, "test_a.py::test_f", F_AND_G, filename="test_a.py")
        assert start_run(db, exec_id, F_AND_G, filename="test_a.py") == ([], [])

    def test_name_without_file(self, db, exec_id):
        record(db, exec_id, "n1", F_AND_G, line=2)

        assert list(db.all_test_executions(exec_id)) == ["n1"]
        db.delete_test_executions(["n1"], exec_id)
        assert db.all_test_executions(exec_id) == {}

    @pytest.mark.usefixtures("f_and_g")
    def test_readonly_judges_without_writing(self, db, exec_id, datafile):
        with DB(datafile, readonly=True) as readonly:
            changed = start_run(readonly, exec_id, G_CHANGED)
            assert changed == (["a.py"], ["test_a.py::test_g"])

        assert start_run(db, exec_id, F_AND_G) == ([], [])
        assert count(db, "fp WHERE stale = 1") == 0
