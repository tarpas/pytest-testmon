"""A file with many tests must cost linear time, not quadratic (issue #292).

Wall-clock assertions are flaky, so these tests count how many times the work
that grows with the size of the file is repeated.
"""

from testmon import pytest_testmon
from tests.test_core import FINGERPRINT1, CoreTestmonDataForTest

pytest_plugins = ("pytester",)

TESTS = 50


class CountedList(list):
    """Counts how many times it is iterated."""

    walks = 0

    def __iter__(self):
        self.walks += 1
        return super().__iter__()


def test_determine_tests_does_not_walk_a_changed_file_per_test(testdir):
    mhashes = CountedList(FINGERPRINT1)
    with CoreTestmonDataForTest(system_packages="default") as tmdata:
        for i in range(TESTS):
            tmdata.write_fixture(f"test_a.py::test_{i}", {"test_a.py": FINGERPRINT1})

        tests = tmdata.db.determine_tests(tmdata.exec_id, {"test_a.py": mhashes})

    assert tests["affected"] == []
    assert mhashes.walks < TESTS


def test_selection_sent_to_xdist_worker_is_looked_up_in_sets():
    select = pytest_testmon.TestmonSelect(
        config=None,
        testmon_data=None,
        selection={
            "deselected_files": ["test_a.py"],
            "deselected_tests": ["test_a.py::test_1"],
            "avg_durations": {},
        },
    )

    assert select.deselected_files == {"test_a.py"}
    assert select.deselected_tests == {"test_a.py::test_1"}
