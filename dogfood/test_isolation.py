from importlib.metadata import distribution

import testmon
import testmon_stable
from testmon.testmon_core import get_data_file_path
from testmon_stable.testmon_stable_core import get_data_file_path as selector_data_file


pytest_plugins = ("pytester",)


def test_distributions():
    source = distribution("pytest-testmon")
    selector = distribution("pytest-testmon-stable")
    assert source.version == testmon.TESTMON_VERSION
    upstream = testmon_stable.TESTMON_STABLE_VERSION
    assert selector.version == upstream + (".stable" if "+" in upstream else "+stable")
    assert source.version != selector.version
    (entry_point,) = selector.entry_points.select(group="pytest11_stable")
    assert entry_point.name == "pytest-testmon-stable"
    assert entry_point.load() is testmon_stable.pytest_testmon_stable


def test_storage(monkeypatch):
    for var in ("TESTMON_DATAFILE", "TESTMON_STABLE_DATAFILE"):
        monkeypatch.delenv(var, raising=False)
    assert get_data_file_path() == ".testmondata"
    assert selector_data_file() == ".testmondata-stable"
    monkeypatch.setenv("TESTMON_DATAFILE", "source.db")
    monkeypatch.setenv("TESTMON_STABLE_DATAFILE", "selector.db")
    assert get_data_file_path() == "source.db"
    assert selector_data_file() == "selector.db"


def test_session_plugins(pytestconfig, pytester):
    assert pytestconfig.pluginmanager.hasplugin("testmon_stable.pytest_testmon_stable")
    assert "pytest-testmon" in pytestconfig.getini("testmon_stable_ignore_dependencies")
    pytester.makepyfile("""
        def test_inner(pytestconfig):
            assert pytestconfig.pluginmanager.hasplugin("pytest-testmon")
            assert not pytestconfig.pluginmanager.hasplugin("testmon_stable.pytest_testmon_stable")
            assert not pytestconfig.pluginmanager.hasplugin("pytest-testmon-stable")
            assert pytestconfig.pluginmanager.hasplugin("TestmonCollect")
    """)
    pytester.runpytest("--testmon").assert_outcomes(passed=1)
