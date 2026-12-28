import socket

import pytest

from testmon.testmon_core import get_data_file_path

pytest_plugins = ("pytester",)

pytest.importorskip("xdist")


@pytest.fixture
def testdir(pytester):
    pytester.makepyfile(
        dependency="""
            def value():
                return 1
        """,
        test_worker="""
            from dependency import value

            def test_worker_shares_the_controller_execution(request):
                assert value() == 1
                assert request.config.workerinput.get("testmon_exec_id") is not None
        """,
        test_unaffected="""
            def test_unaffected():
                pass
        """,
    )
    pytester.runpytest_inprocess("--testmon", "-n", "2").assert_outcomes(passed=2)
    return pytester


def test_selecting_workers_get_the_controller_execution(testdir):
    testdir.makepyfile(
        dependency="""
            def value():
                return 1 + 0
        """
    )
    result = testdir.runpytest_inprocess(
        "--testmon-nocollect", "--testmon-forceselect", "-n", "2"
    )
    result.assert_outcomes(passed=1)


def test_workers_follow_the_controller_to_local_storage(pytester, monkeypatch):
    """testmon.net unreachable: the controller falls back to .testmondata and so do the workers."""
    with socket.socket() as free:  # a port nobody listens on
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    pytester.makeini(f"[pytest]\ntmnet_url = http://127.0.0.1:{port}/\n")
    monkeypatch.setenv("TMNET_API_KEY", "irrelevant")
    pytester.makepyfile(test_a="def test_a():\n    pass\n")

    result = pytester.runpytest_inprocess("--tmnet", "-n", "2")

    result.assert_outcomes(passed=1)
    assert (pytester.path / get_data_file_path()).exists()


def test_worker_digests_match_crlf_git_blobs(pytester):
    (pytester.path / "helper.py").write_bytes(b"def value():\r\n    return 1\r\n")
    (pytester.path / "test_app.py").write_bytes(
        b"from helper import value\r\ndef test_value(): assert value() == 1\r\n"
    )
    pytester.run("git", "init", "-q")
    pytester.run("git", "-c", "core.autocrlf=false", "add", ".")
    pytester.runpytest_subprocess("--testmon", "-n", "2").assert_outcomes(passed=1)
    pytester.runpytest_subprocess("--testmon").assert_outcomes()
