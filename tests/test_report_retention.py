import gc
import weakref

import pytest

from testmon.pytest_testmon import TestmonCollect as Collector
from tests.test_core import CoreTestmonDataForTest

pytest_plugins = ("pytester",)


class CoverageBatch(dict):
    """Allow a weak reference to the coverage payload."""


def phase_report(node, phase, duration, outcome="passed"):
    return pytest.TestReport(
        nodeid=node,
        location=("test_sample.py", 0, node),
        keywords={},
        outcome=outcome,
        longrepr=None,
        when=phase,
        duration=duration,
    )


def test_controller_releases_reports_and_consumed_coverage(testdir, monkeypatch):
    nodes = ["test_sample.py::test_a", "test_sample.py::test_b"]
    saved = {}
    report_refs = []

    with CoreTestmonDataForTest(system_packages="default") as data:
        data.determine_stable()
        collector = Collector(None, data, running_as="controller")
        monkeypatch.setattr(data, "_report", lambda batch: saved.update(batch["tests"]))
        for node in nodes:
            for phase, duration in [("setup", 1), ("call", 2), ("teardown", 4)]:
                failed = node == nodes[0] and phase == "call"
                report = phase_report(
                    node, phase, duration, "failed" if failed else "passed"
                )
                report_refs.append(weakref.ref(report))
                if phase == "teardown":
                    report.nodes_files_lines = CoverageBatch()
                    if node == nodes[-1]:
                        report.nodes_files_lines.update({name: {} for name in nodes})
                        payload_ref = weakref.ref(report.nodes_files_lines)
                collector.pytest_runtest_logreport(report)

        assert {
            node: (row["failed"], row["duration"]) for node, row in saved.items()
        } == {
            nodes[0]: (True, 7),
            nodes[1]: (False, 7),
        }
        # Pytest can keep this teardown report in its terminal statistics.
        gc.collect()
        assert payload_ref() is None
        del report
        gc.collect()
        assert all(ref() is None for ref in report_refs)


def test_worker_batches_can_overlap_on_the_same_nodeid(testdir, monkeypatch):
    node = "test_sample.py::test_a"
    saved = []
    with CoreTestmonDataForTest(system_packages="default") as data:
        data.determine_stable()
        collector = Collector(None, data, running_as="controller")
        monkeypatch.setattr(data, "_report", lambda batch: saved.append(batch["tests"]))
        for phase in ("setup", "call", "teardown"):
            for worker, duration in [("gw0", 1), ("gw1", 2)]:
                failed = worker == "gw0" and phase == "call"
                report = phase_report(
                    node, phase, duration, "failed" if failed else "passed"
                )
                report.worker_id = worker
                if phase == "teardown":
                    report.nodes_files_lines = {node: {}}
                collector.pytest_runtest_logreport(report)
        assert [
            (batch[node]["failed"], batch[node]["duration"]) for batch in saved
        ] == [
            (True, 3),
            (False, 6),
        ]


def test_dependency_set_lifetime_follows_its_results_batch(testdir, monkeypatch):
    class Filename(str):
        """Track the filename shared by the digest key and the dependency record."""

    testdir.makepyfile(shared="VALUE = 1", other="VALUE = 2")
    names = []
    queued = []

    def reached(filename, indexes):
        key = Filename(filename)
        names.append(weakref.ref(key))
        return {key: {11}}

    with CoreTestmonDataForTest(system_packages="default") as data:
        data.determine_stable()
        monkeypatch.setattr(data.names, "reached", reached)
        monkeypatch.setattr(data, "_report", queued.append)
        collector = Collector(None, data, running_as="controller")
        nodes = {"test_a.py::test_a": {}, "test_b.py::test_b": {}}
        for filename in ("shared.py", "other.py", "shared.py"):
            report = phase_report("test_b.py::test_b", "teardown", 1)
            report.nodes_files_lines = nodes
            report.nodes_imports = dict.fromkeys(nodes, [filename])
            collector.pytest_runtest_logreport(report)

        digests = []
        for batch in queued:
            (digest,) = batch["dependency_sets"]
            assert all(
                row["dependency_set"] == digest for row in batch["tests"].values()
            )
            digests.append(digest)
        assert digests[0] == digests[2] != digests[1]
        assert [
            batch["dependency_sets"][digest][0]["filename"]
            for batch, digest in zip(queued, digests)
        ] == ["shared.py", "other.py", "shared.py"]
        del batch
        queued.clear()
        gc.collect()
        assert all(ref() is None for ref in names)
