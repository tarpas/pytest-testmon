# -*- coding: utf-8 -*-
"""
Main module of testmon pytest plugin.
"""

import time
import xmlrpc.client
import os

from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache

from pathlib import Path
from typing import NamedTuple
import pytest

from _pytest.config import ExitCode, Config
from _pytest.terminal import TerminalReporter

from testmon.configure import TmConf
from testmon.process_code import git_blob_sha, read_bytes

from testmon.testmon_core import (
    TestmonCollector,
    eval_environment,
    TestmonData,
    home_file,
    RemoteDB,
    own_line,
    TestmonException,
    get_test_execution_class_name,
    get_test_execution_module_name,
    cached_relpath,
    timeout_transport,
)
from testmon import codec, configure
from testmon.common import get_logger, get_system_packages

SURVEY_NOTIFICATION_INTERVAL = timedelta(days=28)

logger = get_logger(__name__)


def pytest_addoption(parser):
    group = parser.getgroup(
        "automatically select tests affected by changes (pytest-testmon)"
    )

    group.addoption(
        "--testmon",
        action="store_true",
        dest="testmon",
        help=(
            "Select tests affected by changes (based on previously collected data) "
            "and collect + write new data (.testmondata file). "
            "Either collection or selection might be deactivated "
            "(sometimes automatically). See below."
        ),
    )

    group.addoption(
        "--testmon-noselect",
        action="store_true",
        dest="testmon_noselect",
        help=(
            "Reorder and prioritize the tests most likely to fail first, but don't deselect anything. "
            "Forced if you use -m, -k, -l, -lf, test_file.py::test_name"
        ),
    )

    group.addoption(
        "--testmon-nocollect",
        action="store_true",
        dest="testmon_nocollect",
        help=(
            "Run testmon but deactivate the collection and writing of testmon data. "
            "Forced if you run under debugger or coverage."
        ),
    )

    group.addoption(
        "--testmon-forceselect",
        action="store_true",
        dest="testmon_forceselect",
        help=(
            "Run testmon and select only tests affected by changes "
            "and satisfying pytest selectors at the same time."
        ),
    )

    group.addoption(
        "--no-testmon",
        action="store_true",
        dest="no-testmon",
        help=(
            "Turn off (even if activated from config by default).\n"
            "Forced if neither read nor write is possible "
            "(debugger plus test selector)."
        ),
    )

    group.addoption(
        "--testmon-env",
        action="store",
        type=str,
        dest="environment_expression",
        default="",
        help=(
            "This allows you to have separate coverage data within one"
            " .testmondata file, e.g. when using the same source"
            " code serving different endpoints or Django settings."
        ),
    )
    group.addoption(
        "--testmon-singleprocess",
        action="store_false",
        dest="testmon_singleprocess",
        help="Don't track subprocesses",
    )
    group.addoption(
        "--tmnet",
        action="store_true",
        dest="tmnet",
        help=(
            "Use tmnet cloud for storage instead of .testmondata file used by --testmon (see https://www.testmon.net)."
        ),
    )

    group.addoption(
        "--tmnet-mirror",
        action="store_true",
        dest="tmnet_mirror",
        help=(
            "With --tmnet, also record every result in the local .testmondata. "
            "Deprecated, to be removed in pytest-testmon 3.1."
        ),
    )

    parser.addini("environment_expression", "environment expression", default="")
    parser.addini(
        "testmon_ignore_dependencies",
        "ignore dependencies",
        type="args",
        default=[],
    )
    parser.addini("tmnet_url", "URL of the testmon.net api server.")
    parser.addini("tmnet_api_key", "testmon api key")


def testmon_options(config):
    result = []
    for label in [
        "testmon",
        "no-testmon",
        "environment_expression",
        "testmon_singleprocess",
    ]:
        if config.getoption(label):
            result.append(label.replace("testmon_", ""))
    return result


def resolve_api_key(ini_key, inipath, environ):
    """TMNET_API_KEY from the environment wins over tmnet_api_key in the ini file.

    An empty environment variable (e.g. a CI secret unavailable to a fork) counts
    as unset."""
    ini_key = (ini_key or "").strip()
    env_key = environ.get("TMNET_API_KEY", "").strip()
    if env_key and ini_key and env_key != ini_key:
        logger.warning(
            "TMNET_API_KEY is set in the environment and tmnet_api_key in %s. "
            "Using the one from the environment.",
            inipath,
        )
    return env_key or ini_key


def init_testmon_data(config: Config):
    if get_running_as(config) == "worker":
        # The controller decides what to run and saves the results (TestmonXdistSync);
        # a worker has no storage, so all workers collect the same tests.
        config.testmon_data = None
        return

    environment = config.getoption("environment_expression") or eval_environment(
        config.getini("environment_expression")
    )
    ignore_dependencies = config.getini("testmon_ignore_dependencies")

    system_packages = get_system_packages(ignore=ignore_dependencies)

    url = config.getini("tmnet_url")
    rpc_proxy = None
    connect = None

    if config.testmon_config.tmnet or getattr(config, "tmnet", None):
        rpc_proxy = getattr(config, "tmnet", None)

        if not url:
            url = "https://api1.testmon.net/"
        if not rpc_proxy:
            tmnet_api_key = resolve_api_key(
                config.getini("tmnet_api_key"), config.inipath, os.environ
            )

            if not tmnet_api_key:
                raise ValueError(
                    "TMNET_API_KEY is required when using --tmnet. "
                    "Please set it in pytest.ini, pyproject.toml, or as an environment variable. "
                )

            headers = [("x-api-key", tmnet_api_key.strip())]
            rpc_proxy = xmlrpc.client.ServerProxy(
                url,
                allow_none=True,
                transport=timeout_transport(url, headers=headers),
            )

            def connect(path, timeout):
                """One more connection to the server, for a path of protocol 2: "q"
                answers the question, "w" takes the facts."""
                return xmlrpc.client.ServerProxy(
                    url.rstrip("/") + "/" + path,
                    allow_none=True,
                    transport=timeout_transport(
                        url, headers=headers, timeout=timeout, gzip_requests=True
                    ),
                )

    testmon_data: TestmonData = TestmonData.for_local_run(
        rootdir=str(config.rootpath),
        database=rpc_proxy,
        environment=environment,
        system_packages=system_packages,
        mirror=config.getoption("tmnet_mirror"),
        connect=connect,
        url=url if rpc_proxy else None,
    )
    testmon_data.determine_stable(explicit_files(config))
    config.testmon_data = testmon_data


def explicit_files(config):
    """The files pytest was started for, relative to the rootdir."""
    files = set()
    for arg in config.args:
        path = os.path.join(str(config.invocation_params.dir), str(arg).split("::")[0])
        if os.path.isfile(path):
            files.add(cached_relpath(path, str(config.rootpath)))
    return files


def get_running_as(config):
    if hasattr(config, "workerinput"):
        return "worker"

    if getattr(config.option, "dist", "no") == "no":
        return "single"

    return "controller"


def register_plugins(config, should_select, should_collect, cov_plugin):
    if should_select or should_collect:
        config.pluginmanager.register(
            TestmonSelect(
                config,
                config.testmon_data,
                selection=getattr(config, "workerinput", {}).get("testmon_selection"),
            ),
            "TestmonSelect",
        )

    if should_collect:
        config.pluginmanager.register(
            TestmonCollect(
                TestmonCollector(
                    str(config.rootpath),
                    testmon_labels=testmon_options(config),
                    cov_plugin=cov_plugin,
                    # A worker doesn't compute fingerprints, so it has no parse to share.
                    source_tree=(
                        None
                        if get_running_as(config) == "worker"
                        else config.testmon_data.source_tree
                    ),
                ),
                config.testmon_data,
                running_as=get_running_as(config),
            ),
            "TestmonCollect",
        )
    if (should_select or should_collect) and config.pluginmanager.hasplugin("xdist"):
        config.pluginmanager.register(TestmonXdistSync(sync=should_collect))


def pytest_configure(config):
    coverage_stack = None
    try:
        from tmnet.testmon_core import (  # pylint: disable=import-outside-toplevel
            Testmon as UberTestmon,
        )

        coverage_stack = UberTestmon.coverage_stack
    except ImportError:
        pass

    cov_plugin = None
    cov_plugin = config.pluginmanager.get_plugin("_cov")

    tm_conf = configure.header_collect_select(
        config, coverage_stack, cov_plugin=cov_plugin
    )
    config.testmon_config: TmConf = tm_conf
    if tm_conf.select or tm_conf.collect:
        if config.pluginmanager.has_plugin(
            "TestmonSelect"
        ) or config.pluginmanager.has_plugin("TestmonCollect"):
            pytest.exit("You cannot use two instances of testmon plugin.")
        try:
            init_testmon_data(config)
            register_plugins(config, tm_conf.select, tm_conf.collect, cov_plugin)
        except TestmonException as error:
            pytest.exit(str(error))


def pytest_report_header(config):
    tm_conf = config.testmon_config

    if (
        getattr(config, "testmon_data", None) is None
    ):  # an xdist worker: nobody reads it
        return tm_conf.message

    if tm_conf.collect or tm_conf.select:
        unstable_files = getattr(config.testmon_data, "unstable_files", set())
        environment = config.testmon_data.environment

        tm_conf.message += changed_message(
            config,
            environment,
            config.testmon_data.system_packages_change,
            tm_conf.select,
            config.testmon_data.unchanged_files,
            unstable_files,
        )

        show_survey_notification = True
        last_notification_date = config.testmon_data.setting(
            "last_survey_notification_date"
        )
        if last_notification_date:
            last_notification_date = date.fromisoformat(last_notification_date)
            if date.today() - last_notification_date < SURVEY_NOTIFICATION_INTERVAL:
                show_survey_notification = False
            else:
                config.testmon_data.set_setting(
                    "last_survey_notification_date", date.today().isoformat()
                )
        else:
            config.testmon_data.set_setting(
                "last_survey_notification_date", date.today().isoformat()
            )

        if show_survey_notification:
            tm_conf.message += (
                "\nHelp shape testmon! Tell us what saves you time "
                "and what we can improve: https://testmon.org/survey"
            )
    return tm_conf.message


def changed_message(
    config,
    environment,
    packages_change,
    should_select,
    unchanged_files,
    unstable_files,
):
    message = ""
    if should_select:
        changed_files_msg = ", ".join(unstable_files)
        if changed_files_msg == "" or len(changed_files_msg) > 100:
            changed_files_msg = str(len(config.testmon_data.unstable_files))

        if config.testmon_data.new_db:
            message += "new DB, "
        else:
            message += (
                "The packages installed in your Python environment have been changed. "
                "All tests have to be re-executed. "
                if packages_change
                else f"changed files: {changed_files_msg}, unchanged files: {unchanged_files}, "
            )
    if config.testmon_data.environment:
        message += f"environment: {environment}"
    return message


def pytest_unconfigure(config):
    if getattr(config, "testmon_data", None):
        config.testmon_data.close_connection()


class PhaseResult(NamedTuple):
    outcome: str
    duration: float


class TestmonCollect:
    def __init__(
        self, testmon, testmon_data: TestmonData, running_as="single", cov_plugin=None
    ):
        self.testmon_data: TestmonData = testmon_data
        self.testmon: TestmonCollector = testmon
        self._running_as = running_as

        self.pending_phases = defaultdict(dict)
        self.raw_test_names = []
        self.cov_plugin = cov_plugin
        self._sessionstarttime = time.time()

    @pytest.hookimpl(trylast=True, hookwrapper=True)
    def pytest_make_collect_report(self, collector):  # pylint: disable=unused-argument
        module = None
        if (
            self.testmon_data is not None
            and isinstance(collector, pytest.Module)
            and collector.path.suffix == ".py"
            and not collector.config.option.collectonly
        ):
            module = self._snapshot_module(collector.path, collector.config.rootpath)
        outcome = yield
        self.raw_test_names.extend(found_tests(outcome))
        if module is not None and not isinstance(self.testmon_data.db, RemoteDB):
            # A package initializer can run between our snapshot and pytest
            # reading the test module. Neither version is safe to cache then.
            try:
                data = read_bytes(collector.path)
            except OSError:
                data = None
            if data is None or (
                module.fs_fsha != git_blob_sha(data)
                and module.fs_fsha != git_blob_sha(data.replace(b"\r\n", b"\n"))
            ):
                self.testmon_data.changed_during_collection.add(module.filename)

    def _snapshot_module(self, path, root):
        # Keep the source pytest is about to import. An edit during collection
        # must not become the baseline for tests that ran the previous version.
        try:
            if not path.is_relative_to(root) or not path.resolve().is_relative_to(
                root.resolve()
            ):
                return
            module = self.testmon_data.source_tree.get_file(
                path.relative_to(root).as_posix()
            )
            if module is not None:
                _ = module.source_code  # Git-tracked files are read lazily.
                return module
        except (OSError, SyntaxError, UnicodeError, LookupError):
            # Let pytest report unreadable files and invalid source encodings.
            pass

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, session, config, items):  # pylint: disable=unused-argument
        should_sync = not session.testsfailed and self._running_as in (
            "single",
            "controller",
        )
        if should_sync:
            # The names are from before any deselection; only an argument that names a
            # test or a class keeps pytest from collecting the rest of the file.
            config.testmon_data.sync_db_fs_tests(
                retain=set(self.raw_test_names),
                complete=not any("::" in arg for arg in config.args),
            )

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):  # pylint: disable=unused-argument
        self.testmon.start_testmon(
            name_of(item),
            name_of(nextitem) if nextitem else None,
            own_line(item, str(item.config.rootpath)),
        )
        result = yield
        if result.excinfo and issubclass(result.excinfo[0], BaseException):
            self.testmon.discard_current()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):  # pylint: disable=unused-argument
        result = yield

        if name_of(item) != item.nodeid:
            result.get_result().testmon_name = name_of(item)
        if call.when == "teardown":
            report = result.get_result()
            report.nodes_files_lines = self.testmon.get_batch_coverage_data()
            report.nodes_imports = self.testmon.nodes_imports(report.nodes_files_lines)
            report.module_index = self.testmon.module_index(report.nodes_files_lines)
            result.force_result(
                report
            )  # under xdist, report is serialized on the worker and sent to the controller

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report):
        if self._running_as == "worker":
            return

        # Workers flush independently and can run the same nodeid (--dist=each).
        worker = getattr(report, "worker_id", None)
        name = getattr(report, "testmon_name", report.nodeid)
        phases = self.pending_phases[worker].setdefault(name, {})
        phases[report.when] = PhaseResult(report.outcome, report.duration)
        if report.when == "teardown" and hasattr(report, "nodes_files_lines"):
            # Pytest's terminal statistics may retain the report until exit.
            # These fields belong to testmon and have already crossed the wire.
            nodes = report.__dict__.pop("nodes_files_lines")
            imports = report.__dict__.pop("nodes_imports", None)
            index = report.__dict__.pop("module_index", None)
            if nodes:
                self._save_batch(worker, nodes, imports, index)

    def _save_batch(self, worker, nodes, imports, index):
        pending = self.pending_phases[worker]
        executions, dependency_sets = self.testmon_data.get_tests_fingerprints(
            nodes, pending, imports, index
        )
        self.testmon_data.save_test_execution_file_fps(executions, dependency_sets)
        for node in nodes:
            pending.pop(node, None)

    def pytest_keyboard_interrupt(self, excinfo):  # pylint: disable=unused-argument
        if self._running_as == "single":
            nodes = self.testmon.get_batch_coverage_data()
            self._save_batch(
                None,
                nodes,
                self.testmon.nodes_imports(nodes),
                self.testmon.module_index(nodes),
            )
            self.testmon.close()

    def pytest_sessionfinish(self, session):  # pylint: disable=unused-argument
        if self._running_as in ("single", "controller"):
            self.testmon_data.finish_execution(
                time.time() - self._sessionstarttime,
                session.config.testmon_config.select,
            )
        self.testmon.close()


class TestmonXdistSync:
    def __init__(self, sync=True):
        self.await_nodes = 0
        self.sync = sync
        self._selection = None

    def pytest_configure_node(self, node):
        """Controller side, once per worker: send it what to deselect and how to order.

        Deciding once here, instead of each worker asking the storage, keeps the workers'
        collections identical (xdist requires it) whatever happens to testmon.net meanwhile.
        """
        # Count the node here, before it starts: counting it when it reports ready would let a
        # fast worker's collection trigger sync_db_fs_tests while a slow one is still collecting.
        self.await_nodes += 1

        if self._selection is None:
            select: TestmonSelect = node.config.pluginmanager.get_plugin(
                "TestmonSelect"
            )
            self._selection = {
                "deselected_files": list(select.deselected_files),
                "unlisted_files": list(select.unlisted_files),
                "deselected_tests": list(select.deselected_tests),
                "to_run": list(select.to_run),
                "checked_files": {
                    file: digest.hex() for file, digest in select.checked_files.items()
                },
                "avg_durations": dict(select.avg_durations),
            }
            # One worker says in the end what it collected, before anything was
            # deselected: all workers collect the same.
            node.workerinput["testmon_report_collected"] = True
        node.workerinput["testmon_exec_id"] = node.config.testmon_data.exec_id
        node.workerinput["testmon_selection"] = self._selection

    def pytest_xdist_node_collection_finished(self, node, ids):  # pylint: disable=invalid-name
        self.await_nodes += -1
        if self.await_nodes == 0 and self.sync:
            # Remember runnable tests even if the worker later crashes. Collection
            # errors and deselection can both leave names out of this list.
            if node.config.getoption("dist") == "loadgroup" and xdist_renames():
                ids = map(without_group, ids)
            node.config.testmon_data.sync_db_fs_tests(retain=set(ids), complete=False)

    def pytest_testnodedown(self, node, error):  # pylint: disable=unused-argument
        collected = getattr(node, "workeroutput", {}).get("testmon_collected")
        if collected is not None and self.sync:
            node.config.testmon_data.sync_db_fs_tests(
                retain=collected,
                complete=not any("::" in arg for arg in node.config.args),
            )


def found_tests(outcome):
    """The tests in the report of a collector (the outcome of pytest_make_collect_report,
    seen by a wrapper that is the last one): what it found, before a plugin or pytest
    takes a part of it (--lf, an argument that names a test). Also the items pytest
    does not make from a Python name, as the tests of a unittest.TestCase.

    A test that is found and does not run has to be known, or its file is not
    collected again while the known tests of the file are stable."""
    report = outcome.excinfo is None and outcome.get_result()
    return [
        node.nodeid
        for node in (report and report.passed and report.result) or ()
        if isinstance(node, pytest.Item)
    ]


@lru_cache(maxsize=None)
def xdist_renames():
    """Up to 3.8, xdist appends "@group" to the node ids of grouped tests on the
    workers, after collection, with --dist loadgroup. 3.9 sends the groups separately."""
    from xdist.remote import WorkerInteractor  # pylint: disable=import-outside-toplevel

    return hasattr(WorkerInteractor, "pytest_collection_modifyitems")


def name_of(item):
    """The node id of the item without the group, see xdist_renames. Any other change
    of a node id stays: another plugin can tell two tests apart by it."""
    # xdist sets the option on the workers.
    if not item.config.getoption("loadgroup", False) or not xdist_renames():
        return item.nodeid
    if not hasattr(item, "_testmon_group"):
        # Once, before the test runs: it can add marks. As xdist builds it.
        groups = {
            str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
            for mark in item.iter_markers("xdist_group")
        }
        item._testmon_group = "@" + "_".join(sorted(groups)) if groups else ""
    group = item._testmon_group
    if group and item.nodeid.endswith(group):
        return item.nodeid[: -len(group)]
    return item.nodeid


def without_group(nodeid):
    """name_of for the ids that a worker sends to the controller, which has no marks:
    the group starts at the first "@" after the parameters or, without parameters, in
    the name of the test. A group with a "]" is not found; its test is then known under
    a second name until the next complete collection."""
    start = nodeid.find("@", max(nodeid.find("::"), nodeid.rfind("]")))
    return nodeid if start < 0 or "::" not in nodeid else nodeid[:start]


def sort_items_by_duration(items, avg_durations) -> None:
    items.sort(key=lambda item: avg_durations[name_of(item)])
    items.sort(
        key=lambda item: avg_durations[get_test_execution_class_name(name_of(item))]
    )
    items.sort(
        key=lambda item: avg_durations[get_test_execution_module_name(name_of(item))]
    )


def format_time_saved(seconds):
    if not seconds:
        seconds = 0
    if seconds >= 3600:
        return f"{int(seconds / 3600)}h {int((seconds % 3600) / 60)}m"
    return f"{int(seconds / 60)}m {int((seconds % 60) % 60)}s"


class TestmonSelect:  # pylint: disable=too-many-instance-attributes
    def __init__(self, config, testmon_data: TestmonData, selection=None):
        """`selection`: on an xdist worker, the controller's decision (no testmon_data)."""
        self.testmon_data: TestmonData = testmon_data
        self.config = config
        self._interrupted = False
        self._avg_durations = None
        self._deselected = 0
        # {test file: node ids} as the collectors find them, before anything is taken away.
        self.collected = {}
        self.report_collected = bool(
            getattr(config, "workerinput", {}).get("testmon_report_collected")
        )

        # Sets: all are looked up once per collected file or test (issue #292).
        if selection is not None:
            self.deselected_files = set(selection["deselected_files"])
            self.unlisted_files = set(selection["unlisted_files"])
            self.deselected_tests = set(selection["deselected_tests"])
            self.to_run = set(selection["to_run"])
            self.checked_files = {
                file: bytes.fromhex(digest)
                for file, digest in selection["checked_files"].items()
            }
            self._avg_durations = defaultdict(int, selection["avg_durations"])
            return

        # A file whose tests are all stable is not collected; of a file with tests to
        # run, the stable ones are deselected. A test that failed runs again.
        # .testmondata knows the stable tests by name. testmon.net names the tests to
        # run: in a file to collect the others are deselected, if they are those it
        # expects there (checked_files); if pytest collects others, the file runs.
        # Where it does not know the tests of a file, it names the stable ones too.
        # pytest collects a stable file all the same if it was started for it. Then its
        # stable tests are deselected by name, or all of them (unlisted_files).
        self.deselected_files = set(testmon_data.skip_files)
        self.unlisted_files = set(testmon_data.unlisted_files)
        self.deselected_tests = (
            testmon_data.stable_test_names - testmon_data.failed_test_names
        )
        self.to_run = set(testmon_data.plan.tests) if testmon_data.plan else set()
        self.checked_files = dict(testmon_data.checked_files)

    @property
    def avg_durations(self):
        if self._avg_durations is None:
            self._avg_durations = self.testmon_data.avg_durations
        return self._avg_durations

    def pytest_ignore_collect(self, collection_path: Path, config):
        strpath = cached_relpath(str(collection_path), str(config.rootpath))
        if strpath in self.deselected_files and self.config.testmon_config.select:
            return True
        return None

    @pytest.hookimpl(trylast=True, hookwrapper=True)
    def pytest_make_collect_report(self, collector):  # pylint: disable=unused-argument
        outcome = yield
        for name in found_tests(outcome):
            self.collected.setdefault(home_file(name), []).append(name)

    def expected_files(self):
        """The files where pytest collected, besides the tests to run, exactly the tests
        the plan expects: those are stable."""
        return {
            file
            for file, digest in self.checked_files.items()
            if file in self.collected
            and digest
            == codec.names_digest(
                file, [name for name in self.collected[file] if name not in self.to_run]
            )
        }

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):  # pylint: disable=unused-argument
        if self.report_collected and not session.testsfailed:
            # Check at collection, while failures can only be collection errors.
            session.config.workeroutput["testmon_collected"] = [
                name for names in self.collected.values() for name in names
            ]
        expected = self.expected_files()
        if self.testmon_data is not None:
            self.testmon_data.mismatched_files = (
                set(self.checked_files) & set(self.collected)
            ) - expected
        selected = []
        deselected = []
        for item in items:
            name = name_of(item)
            file = home_file(name)
            if (
                name in self.deselected_tests
                or file in self.unlisted_files
                or (file in expected and name not in self.to_run)
            ):
                deselected.append(item)
            else:
                selected.append(item)
        self._deselected = len(deselected)

        sort_items_by_duration(selected, self.avg_durations)

        if self.config.testmon_config.select:
            items[:] = selected
            session.config.hook.pytest_deselected(
                items=([FakeItemFromTestmon(session.config)] * len(deselected))
            )
        else:
            sort_items_by_duration(deselected, self.avg_durations)
            items[:] = selected + deselected

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if (
            self.deselected_tests or self.deselected_files or self._deselected
        ) and exitstatus == ExitCode.NO_TESTS_COLLECTED:
            session.exitstatus = ExitCode.OK

    @pytest.hookimpl(trylast=True)
    def pytest_terminal_summary(self):
        if self._interrupted or self.testmon_data is None:
            return

        if not self.config.option.verbose >= 2:
            return

        (
            run_saved_time,
            run_all_time,
            run_saved_tests,
            run_all_tests,
            total_saved_time,
            total_all_time,
            total_saved_tests,
            total_tests_all,
        ) = self.testmon_data.fetch_saving_stats(self.config.testmon_config.select)

        terminal_reporter = TerminalReporter(self.config)
        potential_or_not = ""
        if not self.config.testmon_config.select:
            potential_or_not = "Potential t"
        else:
            potential_or_not = "T"
        terminal_reporter.section(
            f"{potential_or_not}estmon savings (deselected/no testmon)",
            "=",
            **{"blue": True},
        )

        try:
            tests_all_ratio = f"{100.0 * total_saved_tests / total_tests_all:.0f}"
        except ZeroDivisionError:
            tests_all_ratio = "0"
        try:
            tests_current_ratio = f"{100.0 * run_saved_tests / run_all_tests:.0f}"
        except ZeroDivisionError:
            tests_current_ratio = "0"
        msg = f"this run: {run_saved_tests}/{run_all_tests} ({tests_current_ratio}%) tests, "
        msg += format_time_saved(run_saved_time) + "/" + format_time_saved(run_all_time)
        msg += f", all runs: {total_saved_tests}/{total_tests_all} ({tests_all_ratio}%) tests, "
        msg += (
            format_time_saved(total_saved_time)
            + "/"
            + format_time_saved(total_all_time)
        )
        terminal_reporter.write_line(msg)

    def pytest_keyboard_interrupt(self, excinfo):  # pylint: disable=unused-argument
        self._interrupted = True


class FakeItemFromTestmon:  # pylint: disable=too-few-public-methods
    def __init__(self, config):
        self.config = config
