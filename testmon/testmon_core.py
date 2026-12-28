import dis
import fnmatch
import gzip
import hashlib
import inspect
import os
import random
import sys
import sysconfig
import textwrap
import time
from base64 import b64encode
from contextlib import contextmanager
from functools import lru_cache
from collections import defaultdict
import xmlrpc.client
from urllib.parse import unquote, urlsplit
from xmlrpc.client import ServerProxy

try:
    from pytest_cov.plugin import CovPlugin
except ImportError:
    pass
import pytest
from coverage import Coverage, CoverageData
from coverage.exceptions import CoverageException

from testmon import db
from testmon import TESTMON_VERSION as TM_CLIENT_VERSION
from testmon.common import (
    get_logger,
    get_system_packages,
    drop_patch_version,
    FINGERPRINT_POLICY_SEPARATOR,
    git_current_head,
    git_heads,
)

from testmon.process_code import (
    covered_blocks,
    get_source_sha,
    Module,
)
from testmon.imports import ImportGraph, NameGraph

from testmon.common import DepsNOutcomes, FileFp, TestExecutions
from testmon.codec import FAILED, RUN_ALL, SKIP
from testmon.stores import (  # pylint: disable=unused-import
    REMOTE_ERRORS,
    CallsStore,
    NotSupported,
    Question,
    RemoteStore,
    collect_mhashes,  # noqa: F401 (these three: imported from here by tests and tools)
    home_file,
    is_python_file,  # noqa: F401
    not_run_yet,  # noqa: F401
    unmatched_file,
    RACY_NS,
)

# Bump when results from an earlier collector can lack a required dependency.
# 2: name blocks. A test depends on the blocks of the names it reads, also in other modules.
FINGERPRINT_VERSION = 2

TEST_BATCH_SIZE = 250

CHECKUMS_ARRAY_TYPE = "I"
DB_FILENAME = ".testmondata"

logger = get_logger(__name__)


def get_data_file_path():
    return os.environ.get("TESTMON_DATAFILE", DB_FILENAME)


def own_line(item, rootdir):
    """(file, line) in the body of the test's own function, or None.

    A test depends on its function's block also when the body does not run (a skip
    marker). The function is found from the item, not from the node id: it may be defined
    in a base class, also in another file.
    """
    try:
        function = item.obj
        function = inspect.unwrap(getattr(function, "__func__", function))
        code = function.__code__
    except Exception:  # pylint: disable=broad-except
        return None  # not a Python function: a doctest, an item of a plugin
    lines = [line for _, line in dis.findlinestarts(code) if line]
    filename = cached_relpath(code.co_filename, rootdir)
    if not lines or filename.startswith("../") or not is_python_file(filename):
        return None
    return filename, max(lines)


class TestmonException(Exception):
    pass


class SourceTree:
    """
    - reads files from file_system and caches them in memory
      (if the file was once read, let's use the on memory
      copy for further operations. Also caches the mtime.)
    - store rootdir and convert between relative and absolute paths
    - mockability (unit tests without filesystem, check if the file is changed
      based on mtime, fsha)
    """

    def __init__(self, rootdir, packages=None):
        self.rootdir = rootdir
        self.packages = packages
        self.cache: dict = {}
        self.started_ns = time.time_ns()
        self.versions = None
        self._fresh = set()

    def get_file(self, filename):
        if filename not in self.cache:
            code, fsha = get_source_sha(directory=self.rootdir, filename=filename)
            if self.versions is not None:
                self._fresh.add(filename)
            if fsha:
                try:
                    fs_mtime = os.path.getmtime(os.path.join(self.rootdir, filename))
                    self.cache[filename] = Module(
                        source_code=code,
                        mtime=fs_mtime,
                        ext=filename.rsplit(".", 1)[1],
                        fs_fsha=fsha,
                        filename=filename,
                        rootdir=self.rootdir,
                    )
                except FileNotFoundError:
                    self.cache[filename] = None
            else:
                self.cache[filename] = None
        return self.cache[filename]

    def remember(self, filename):
        """A baseline for later comparison, separate from the parsed module cache."""
        if filename in self.versions:
            return
        module = self.cache.get(filename)
        try:
            self.versions[filename] = (
                module.initial_fsha
                if module
                else get_source_sha(self.rootdir, filename)[1]
            )
        except (OSError, SyntaxError, UnicodeError, LookupError):
            self.versions[filename] = None

    def _changes(self, name):
        """Compare the source used to build a fingerprint with the run's inputs."""
        try:
            module = self.get_file(name)
            if module is None:
                return frozenset()
            before = self.versions.get(name, module.initial_fsha)
            if name not in self._fresh:
                diff = module.disk_changes()
            else:
                # A fresh read. Materialize a lazy Git entry to verify the digest.
                _ = module.source_code
                diff = None
            if not module.matches_digest(before):
                return frozenset()
            if name not in self.versions:
                # Unknown until coverage processing. Bound both sides of the
                # window so a file dated in the future can become stable.
                stat = os.stat(os.path.join(self.rootdir, name))
                latest = time.time_ns() + RACY_NS
                if self.started_ns - RACY_NS <= stat.st_mtime_ns <= latest:
                    return frozenset()
                # On Unix an edit can still be visible in ctime even if the
                # writer supplied a timestamp from a faster clock.
                if (
                    stat.st_mtime_ns > latest
                    and self.started_ns <= stat.st_ctime_ns <= latest
                ):
                    return frozenset()
            return diff
        except (OSError, SyntaxError, UnicodeError, LookupError):
            return frozenset()

    def affected(self, context, covered, imported, checksums, checked):
        """Check each helper once per batch, even when many tests share it."""
        if self.versions is None:
            return False
        # The controller may have read a test for the first time after the
        # worker ran it. Compare the fingerprint's source with the worker's
        # digest. A single-process run already has the collected test cached.
        home = home_file(context)
        if home in covered and home in self.versions:
            module = self.cache.get(home)
            if module is None or not module.matches_digest(self.versions[home]):
                return True
        # A missing or invalid source may have no blocks. Also include paths
        # reached only through NameGraph.
        paths = set(covered).union(imported, checksums)
        paths.discard(home)
        for name in paths:
            if name not in checked:
                checked[name] = self._changes(name)
            diff = checked[name]
            if diff is not None and (
                name in covered
                or not checksums.get(name)
                or not diff.issuperset(checksums[name])
            ):
                return True
        return False

    def finish_batch(self):
        # Any module first loaded by this batch (including by ImportGraph)
        # will need a fresh comparison if used again in a later batch.
        self._fresh.clear()


@lru_cache(maxsize=1000)
def should_include(cov, filename):
    return cov._should_trace(str(filename), None).trace


def foreign_coverages():
    """The coverages measuring now which this package did not start, from coverage.py's own stack.

    Asked for only by a session which a running test started: there the measuring one may
    belong to a testmon installed under another name, which selects testmon's own tests.
    """
    if "PYTEST_CURRENT_TEST" not in os.environ:
        return []
    try:
        from coverage.collector import Collector  # pylint: disable=import-outside-toplevel

        owners = [
            getattr(collector.should_trace, "__self__", None)
            for collector in Collector._collectors
        ]
    except (ImportError, AttributeError):
        return []
    return [cov for cov in owners if isinstance(cov, Coverage)]


def outer_patterns(cov):
    """The include patterns of a coverage which stops measuring while another one runs."""
    return list(cov.config.run_include or []) + [
        os.path.join(os.path.abspath(source), "*")
        for source in cov.config.source or []
        if os.path.isdir(source)
    ]


REMOTE_TIMEOUT = 60  # seconds, for the connect and for each read
GZIP_THRESHOLD = 1024  # bytes; a larger request is sent compressed


def environment_proxy(url):
    """The HTTP proxy the environment sets for `url`: ("host:port", its headers), or None.

    The variables are those of urllib: https_proxy or http_proxy by the scheme of `url`, and
    no_proxy for the hosts to reach directly, in lower or upper case. The proxy settings of
    macOS and Windows are not read, so a run that reaches testmon.net directly keeps doing so.
    """
    # imported here: only a run with --tmnet needs it
    from urllib import request  # pylint: disable=import-outside-toplevel

    server = urlsplit(url)
    proxies = request.getproxies_environment()
    proxy = proxies.get(server.scheme)
    if not proxy or request.proxy_bypass_environment(server.hostname, proxies):
        return None
    proxy = urlsplit(proxy if "://" in proxy else f"//{proxy}")
    headers = {}
    if proxy.username:
        credentials = unquote(f"{proxy.username}:{proxy.password or ''}").encode()
        headers["Proxy-Authorization"] = f"Basic {b64encode(credentials).decode()}"
    return f"{proxy.hostname}:{proxy.port or 80}", headers


def timeout_transport(url, headers=(), timeout=None, gzip_requests=False):
    """An xmlrpc transport for `url` that gives up after REMOTE_TIMEOUT instead of hanging.

    ServerProxy ignores its own `headers` when given a transport, so they come here. Behind
    a proxy (see environment_proxy) the connection is a tunnel (CONNECT) for http too.
    `timeout` replaces REMOTE_TIMEOUT; the transport's attribute of that name can be set
    before each call. `gzip_requests`: the server is known to read compressed requests.
    """
    base = (
        xmlrpc.client.SafeTransport
        if url.startswith("https")
        else xmlrpc.client.Transport
    )
    proxy = environment_proxy(url)

    class TimeoutTransport(base):
        gzip_requests = False  # set once the server announced that it reads them
        timeout = (
            None  # seconds for the connect and for each read, instead of REMOTE_TIMEOUT
        )

        def make_connection(self, host):
            if proxy:
                address, proxy_headers = proxy
                server, server_headers, _ = self.get_host_info(host)
                connection = super().make_connection(address)
                self._extra_headers = server_headers  # super() took them from `address`
                if not connection.sock:  # a new connection, not the one kept alive
                    connection.set_tunnel(server, headers=proxy_headers)
            else:
                connection = super().make_connection(host)
            connection.timeout = self.timeout or REMOTE_TIMEOUT
            if connection.sock:  # kept alive: the new timeout is for the next read
                connection.sock.settimeout(connection.timeout)
            return connection

        def send_content(self, connection, request_body):
            if self.gzip_requests and len(request_body) > GZIP_THRESHOLD:
                connection.putheader("Content-Encoding", "gzip")
                request_body = gzip.compress(request_body, compresslevel=6)
            super().send_content(connection, request_body)

    transport = TimeoutTransport(headers=headers)
    transport.timeout = timeout
    transport.gzip_requests = gzip_requests
    return transport


class RemoteDB:
    """testmon.net (an xmlrpc proxy) behind the interface of db.DB: the calls of a server
    without protocol 2 (stores.CallsStore makes them).

    Until the tests to run are determined, a failed call raises and TestmonData falls back to
    the local .testmondata. After that (`lenient`) the pytest run must go on: the first failure
    is logged, nothing more is sent, and every call returns "no data".
    """

    NO_DATA = {
        "all_test_executions": dict,
        "fetch_saving_stats": lambda: (0,) * 8,
    }

    def __init__(self, proxy):
        self._proxy = proxy
        self.lenient = False
        self.failed = False

    @property
    def proxy(self):
        return self._proxy

    def __getattr__(self, name):
        def call(*args):
            if not self.failed:
                try:
                    return getattr(self._proxy, name)(*args)
                except REMOTE_ERRORS as exc:
                    if not self.lenient:
                        raise
                    self.failed = True
                    logger.error(
                        "%r error when communicating with testmon.net. The run continues,"
                        " its results are not saved.",
                        exc,
                    )
            return self.NO_DATA.get(name, lambda: None)()

        return call

    def use(self, capabilities):
        """Switch on what the server announced in the result of initiate_execution."""
        if capabilities.get("gzip_requests") and isinstance(self._proxy, ServerProxy):
            self._proxy("transport").gzip_requests = True

    def close(self):
        try:
            if isinstance(self._proxy, ServerProxy):
                self._proxy("close")()  # attribute access would be a remote call
            else:
                self._proxy.close()
        except REMOTE_ERRORS:
            pass


class TestmonData:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """The test results of a run: which tests it has to execute, and what it finds out.

    It asks one store (`plan`) and tells every receiver (`report`); see testmon/stores.py.
    The store is the local .testmondata or testmon.net; with testmon.net, .testmondata is
    what the run continues with when no plan comes, and a second receiver with --tmnet-mirror.
    """

    __test__ = False

    def __init__(
        self,
        rootdir,
        database=None,
        readonly=False,
    ):
        self.rootdir = rootdir
        self.source_tree = SourceTree(rootdir=self.rootdir)

        if database:
            self.db = RemoteDB(database)  # pylint: disable=invalid-name
        else:
            self.db = db.DB(
                os.path.join(self.rootdir, get_data_file_path()), readonly=readonly
            )  # pylint: disable=invalid-name

        # Initialize instance variables (will be set by init methods)
        self.environment = None
        self.exec_id = None
        self.system_packages_change = None
        self.files_of_interest = None
        self.all_files = {}
        self.unstable_test_names = None
        self.unstable_files = None
        self.stable_test_names = None
        self.stable_files = None
        self.failing_tests = None
        self.failed_test_names = None
        self.skip_files = set()  # test files with stable tests only: not collected
        # Those of them whose tests the plan does not name: all their tests are stable.
        self.unlisted_files = set()
        # {test file: digest} of the files where only the named tests run, if the
        # others are those the plan expects (codec.names_digest).
        self.checked_files = {}
        self.mismatched_files = set()  # those of them where pytest collected others
        self.explicit_files = set()  # the files pytest was started for
        self.unchanged_files = 0
        self.store = None  # answers `plan`
        self.receivers = []  # get the facts
        self.plan = None
        self._environment = None  # (name, python version, packages)
        self._metadata = {}
        self._connect = None
        self._url = None
        self._opened = False  # the receivers have the `run` fact
        self._executed = [0, 0.0]  # tests that had to run, and their seconds
        self._settings = {}
        self.names = NameGraph(self.source_tree)

    @classmethod
    def for_local_run(  # pylint: disable=too-many-arguments
        cls,
        rootdir,
        database=None,
        environment=None,
        system_packages=None,
        python_version=None,
        mirror=False,
        connect=None,
        url=None,
    ):
        """`database`: an xmlrpc proxy of testmon.net, instead of the local .testmondata.
        `connect(path, timeout)` makes more proxies of that server (see stores.RemoteStore)."""
        instance = cls(rootdir, database=database, readonly=False)
        instance._init_for_local_run(
            environment, system_packages, python_version, mirror, connect, url
        )
        return instance

    def _init_for_local_run(  # pylint: disable=too-many-arguments
        self,
        environment=None,
        system_packages=None,
        python_version=None,
        mirror=False,
        connect=None,
        url=None,
    ):
        """Internal method to initialize for local run."""
        self.environment = environment if environment else "default"

        if system_packages is None:
            system_packages = get_system_packages()
        system_packages = drop_patch_version(system_packages)
        # Keep the existing key for results collected with import tracking.
        # Old clients could omit import dependencies and used a different key.
        system_packages += (
            f"{FINGERPRINT_POLICY_SEPARATOR}{FINGERPRINT_VERSION},imports=1"
        )

        if not python_version:
            python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

        self._environment = (self.environment, python_version, system_packages)
        # Only testmon.net uses the commits, so only then `git` is asked for them.
        heads = git_heads(self.rootdir) if isinstance(self.db, RemoteDB) else []
        self._metadata = {
            "tm_client_version": TM_CLIENT_VERSION,
            "git_head_sha": heads[0] if heads else git_current_head(),
            # A server that does not know a key ignores it.
            "git_heads": heads,
            "ci": os.environ.get("CI"),
        }
        self._connect, self._url = connect, url
        try:
            self._open_stores(mirror)
        except Exception:
            self._close_storage()  # testmon.net is open, and nobody else closes it
            raise

    def _question(self):
        return Question(
            self._environment, self.source_tree, self._metadata, self.explicit_files
        )

    def _data_file(self):
        return os.path.join(self.rootdir, get_data_file_path())

    def _open_stores(self, mirror=False):
        """The store to ask and the receivers of the facts. .testmondata is opened here
        (its execution is its environment); testmon.net is first reached by `plan`."""
        if isinstance(self.db, RemoteDB):
            self.store = RemoteStore(
                self.db.proxy,
                self.rootdir,
                self._data_file(),
                connect=self._connect,
                url=self._url,
            )
            self.exec_id = self.store.run
            self.receivers = [self.store]
            if mirror:
                self.receivers.append(self._local_store())
        else:
            self.store = CallsStore(self.db, self.rootdir, self.source_tree)
            self.receivers = [self.store]
            self._opened_store(self.store)

    def _local_store(self):
        local = CallsStore(db.DB(self._data_file()), self.rootdir, self.source_tree)
        local.open(self._environment)
        return local

    def _opened_store(self, store):
        """Take what a store of calls says when it opens its execution."""
        self.exec_id = store.open(self._environment, self._metadata)
        self.system_packages_change = store.packages_changed
        self.files_of_interest = store.files_of_interest

    def _close_storage(self):
        """Close what the run asks and writes to: the facts are handed over first."""
        receivers, self.receivers = self.receivers, []
        database, self.db, self.store = self.db, None, None
        for receiver in receivers:
            receiver.close()
        if database is not None and not any(
            getattr(receiver, "database", None) is database for receiver in receivers
        ):
            database.close()

    def _fall_back_to_local(self, exc):
        """No plan from testmon.net: the run continues with .testmondata. What it finds
        out still goes to a testmon.net of protocol 2: every batch stands alone."""
        logger.error(
            "%r error when communicating with testmon.net. (falling back to"
            " .testmondata locally)",
            exc,
        )
        remote, mirrors = self.receivers[0], self.receivers[1:]
        local = mirrors[0] if mirrors else self._local_store()
        if isinstance(remote, RemoteStore):
            remote.no_plan()
            self.receivers = [local, remote]
        else:
            self.receivers = [local]
            remote.close()
        self.db, self.store = local.database, local
        self._opened_store(local)

    @classmethod
    def for_worker(  # pylint: disable=too-many-arguments
        cls,
        rootdir,
        exec_id,
        database=None,
        system_packages_change=None,
        files_of_interest=None,
        environment=None,
    ):
        instance = cls(rootdir, database=database, readonly=True)
        instance._init_for_worker(
            exec_id, system_packages_change, files_of_interest, environment
        )
        return instance

    def _init_for_worker(
        self,
        exec_id,
        system_packages_change=None,
        files_of_interest=None,
        environment=None,
    ):
        """Internal method to initialize for worker run."""
        self.exec_id = exec_id
        self.system_packages_change = system_packages_change
        self.files_of_interest = files_of_interest
        if environment:
            self.environment = environment
        elif not hasattr(self, "environment") or self.environment is None:
            self.environment = "default"

    @property
    def new_db(self):
        # Only local DB instances have file_created attribute
        if isinstance(self.db, db.DB):
            return self.db.file_created
        return False

    def close_connection(self):
        """Release the storage: the sqlite connection, or the transport of a tmnet proxy.
        With testmon.net this waits, within a budget, until the facts are handed over.

        Idempotent. Tests that inspect the data after a run reopen it (see tests/lib4tests.py).
        """
        self._close_storage()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close_connection()

    @property
    def all_tests(self):
        return self.db.all_test_executions(self.exec_id)

    def is_stable(self, test_name):
        """The test need not run: the plan says so by its name, or by its file (a file that
        is stable as a whole, or one where only the named tests run)."""
        if test_name in self.stable_test_names:
            return test_name not in self.failed_test_names
        file = home_file(test_name)
        return file in self.unlisted_files or (
            file in self.checked_files
            and file not in self.mismatched_files
            and test_name not in self.plan.tests
        )

    def get_tests_fingerprints(
        self, nodes_files_lines, reports, nodes_imports=None, module_index=None
    ) -> tuple[TestExecutions, dict[str, list[FileFp]]]:
        """The dependencies of each test, from the lines it covered.

        In a file it executed: the blocks with a covered line, the global block and the
        decorator block. In a module it only imports (nodes_imports): the latter two.
        And the blocks of the names all these read (testmon.imports.NameGraph), followed
        with the module index of the process that ran the tests.
        """
        test_executions_fingerprints = {}
        # Only the current batch shares work for equal dependency sets.
        sets_by_key = {}
        nodes_imports = nodes_imports or {}
        self.names.use(module_index)
        checked = {}
        for context in nodes_files_lines:
            checksums = {}  # filename: checksums of the blocks the test depends on
            executed = []
            covered_files = nodes_files_lines[context]
            imported = nodes_imports.get(context, ())
            for filename, covered in covered_files.items():
                module = self.source_tree.get_file(filename)
                if module is not None:
                    executed.append(filename)
                    checksums.setdefault(filename, set())
                    self._depend(checksums, filename, covered_blocks(module, covered))
            for filename in imported:
                module = self.source_tree.get_file(filename)
                if module:
                    self._depend(checksums, filename, module.around)
            deps_n_outcomes: DepsNOutcomes
            if self.source_tree.affected(
                context, covered_files, imported, checksums, checked
            ):
                # A null digest belongs on the test, never in a shared set.
                deps_n_outcomes = {"deps": (unmatched_file(home_file(context)),)}
            else:
                deps_n_outcomes = {
                    "deps": [
                        self._record(filename, checksums.pop(filename))
                        for filename in executed
                    ]
                }
                if checksums:
                    deps_n_outcomes["dependency_set"] = self.dependency_set(
                        checksums, sets_by_key
                    )

            deps_n_outcomes.update(process_result(reports.get(context, {})))
            deps_n_outcomes["forced"] = self.is_stable(context)
            test_executions_fingerprints[context] = deps_n_outcomes
        self.source_tree.finish_batch()
        return test_executions_fingerprints, dict(sets_by_key.values())

    def _depend(self, checksums, filename, blocks):
        for file, found in self.names.reached(filename, blocks).items():
            checksums.setdefault(file, set()).update(found)

    def _record(self, filename, checksums):
        module = self.source_tree.get_file(filename)
        return {
            "filename": filename,
            "mtime": module.mtime,
            "fsha": module.fs_fsha,
            "method_checksums": sorted(checksums),
        }

    def dependency_set(self, checksums, sets_by_key):
        """Digest of the dependency set for the files a test depends on without
        executing a line there: the modules it imports (see testmon.imports) and the
        blocks of the names it reads. checksums: {filename: checksums of the blocks}.
        Tests with the same dependencies share one record list within this batch.
        """
        key = tuple(
            sorted(
                (filename, tuple(sorted(found)))
                for filename, found in checksums.items()
            )
        )
        if key not in sets_by_key:
            records = [self._record(filename, found) for filename, found in key]
            digest = hashlib.blake2b(
                repr(
                    [(r["filename"], r["fsha"], r["method_checksums"]) for r in records]
                ).encode(),
                digest_size=16,
            ).hexdigest()
            sets_by_key[key] = (digest, records)
        return sets_by_key[key][0]

    def sync_db_fs_tests(self, retain, complete=True):
        """After collection: tell the stores which tests the collected files have.

        retain: the tests that were collected. Without `complete` they may not be all the
        tests of their files (pytest was asked for some of them): then no test is forgotten.

        A known test that is not there any more is forgotten with the list of its file.
        Where the tests are known by name (.testmondata), so are the tests of a file that
        was not collected at all, unless the file exists and has stable tests: pytest may
        have been started for another path. Forgetting only the affected tests of such a
        file would leave it with stable tests alone: it would be skipped at collection
        from then on, and the forgotten tests would never run with the change that
        affected them.
        """
        files = {}
        for test_name in retain:
            files.setdefault(home_file(test_name), set()).add(test_name)
        collected = {
            file: (sorted(test_names), complete) for file, test_names in files.items()
        }
        if complete and self.plan and self.plan.stable is not None:
            # Only a store with named results forgets tests from uncollected files.
            stable = {}
            for test_name in self.stable_test_names:
                stable.setdefault(home_file(test_name), []).append(test_name)
            for file in self.plan.files:
                if file in files or file in self.skip_files:
                    continue
                if file not in stable:
                    collected[file] = ([], True)
                elif not os.path.exists(os.path.join(self.rootdir, file)):
                    collected[file] = (sorted(stable[file]), True)
        if collected:
            self._report({"fact": "collected", "files": collected})

    def determine_stable(self, explicit_files=()):
        """Ask which tests are affected; with testmon.net, any failure means .testmondata.

        explicit_files: the files pytest was started for. It collects them whatever the
        plan says, so the plan has to say which of their tests to run.
        """
        self.explicit_files = set(explicit_files)
        if (
            self.store is None
        ):  # not made by for_local_run: tests that look at a run's data
            self._open_stores()
        if not isinstance(self.db, RemoteDB):
            plan = self.store.plan(self._question())
        else:
            try:
                plan = self._plan_remote()
            except REMOTE_ERRORS as exc:
                self._fall_back_to_local(exc)
                plan = self.store.plan(self._question())
        self._take(plan)
        # The receivers learn about the run now; a testmon.net of protocol 2 with it.
        self._report()

    def _plan_remote(self):
        try:
            return self.store.plan(self._question())
        except NotSupported:
            # The server does not have protocol 2: the calls every release made.
            self.store.abandon()
            self.store = self.receivers[0] = CallsStore(
                self.db, self.rootdir, self.source_tree
            )
            self._opened_store(self.store)
            return self.store.plan(self._question())

    def _take(self, plan):
        """The selection of the run, from the plan of its store."""
        self.plan = plan
        self._settings = dict(plan.settings)
        self.system_packages_change = plan.packages_changed
        self.unstable_test_names = {
            name for name, (state, _) in plan.tests.items() if state != FAILED
        }
        self.failed_test_names = {
            name for name, (state, _) in plan.tests.items() if state == FAILED
        }
        self.failing_tests = sorted(self.failed_test_names)
        # A test that failed and is not affected counts as stable, and runs again.
        self.stable_test_names = (
            set(plan.stable or ()) | set(plan.deselect) | self.failed_test_names
        )
        self.skip_files = {
            file for file, status in plan.files.items() if status == SKIP
        }
        named_files = {home_file(name) for name in plan.tests}
        self.unstable_files = {home_file(name) for name in self.unstable_test_names} | {
            file
            for file, status in plan.files.items()
            if status == RUN_ALL and file not in named_files
        }
        if plan.stable is None:
            # testmon.net names the tests to run. In a file to collect, the others
            # are deselected if they are those the plan expects there; where it does
            # not know the tests of the file, it names the stable ones.
            self.unlisted_files = set(self.skip_files)
            self.checked_files = dict(plan.expected)
        else:
            self.unlisted_files, self.checked_files = set(), {}
        self.mismatched_files = set()
        if plan.all_files is None:
            # testmon.net tells about the test files, and how many files it knows.
            self.all_files = set(plan.files)
            self.stable_files = set(self.skip_files)
            self.unchanged_files = max(plan.known_files - len(self.unstable_files), 0)
        else:
            self.all_files = set(plan.all_files)
            self.stable_files = self.all_files - self.unstable_files
            self.unchanged_files = len(self.stable_files)

    @property
    def avg_durations(self) -> dict:
        stats = defaultdict(lambda: {"test_execution": 0, "sum_duration": 0})

        if self.plan is None:  # not asked yet: what the storage has
            durations = {
                name: outcome.get("duration")
                for name, outcome in self.all_tests.items()
            }
        else:
            durations = {
                **(self.plan.stable or {}),
                **self.plan.deselect,
                **{name: duration for name, (_, duration) in self.plan.tests.items()},
            }
        for test_execution_id, duration in durations.items():
            class_name = get_test_execution_class_name(test_execution_id)
            module_name = get_test_execution_module_name(test_execution_id)

            stats[test_execution_id]["test_execution"] += 1
            stats[test_execution_id]["sum_duration"] = duration or 0
            if class_name:
                stats[class_name]["test_execution"] += 1
                stats[class_name]["sum_duration"] += stats[test_execution_id][
                    "sum_duration"
                ]
            stats[module_name]["test_execution"] += 1
            stats[module_name]["sum_duration"] += stats[test_execution_id][
                "sum_duration"
            ]

        durations = defaultdict(lambda: 0)
        for key, stats in stats.items():
            durations[key] = stats["sum_duration"] / stats["test_execution"]

        return durations

    def _report(self, *facts):
        """Hand facts to every receiver; the first time, the `run` fact goes ahead of them."""
        if not self._opened:
            self._opened = True
            facts = (
                {
                    "fact": "run",
                    "environment": self._environment,
                    "metadata": self._metadata,
                },
                *facts,
            )
        for receiver in self.receivers:
            receiver.report(list(facts))

    def save_test_execution_file_fps(
        self, test_executions_fingerprints, dependency_sets=None
    ):
        for outcome in test_executions_fingerprints.values():
            if "duration" in outcome and not outcome.get("forced"):
                self._executed[0] += 1
                self._executed[1] += outcome.get("duration") or 0
        self._report(
            {
                "fact": "results",
                "tests": test_executions_fingerprints,
                # The sets the tests name in "dependency_set": {digest: records}.
                "dependency_sets": dependency_sets or {},
            }
        )

    def finish_execution(self, duration, select):
        saved_time, all_time, saved_tests, all_tests = self._run_stats()
        self._report(
            {
                "fact": "finish",
                "duration": duration,
                "select": bool(select),
                "tests_all": all_tests,
                "tests_saved": saved_tests,
                "time_all": all_time,
                "time_saved": saved_time,
            }
        )

    def _run_stats(self):
        """(seconds saved, of all, tests saved, of all) of this run, as far as the plan
        tells: the stable tests are saved, and the others ran."""
        stable_tests = self.plan.stable_tests if self.plan else 0
        stable_seconds = self.plan.stable_seconds if self.plan else 0.0
        return (
            stable_seconds,
            stable_seconds + self._executed[1],
            stable_tests,
            stable_tests + self._executed[0],
        )

    def fetch_saving_stats(self, select):
        """Of this run and of all runs: seconds saved, of all, tests saved, of all."""
        if hasattr(self.store, "saving_stats"):
            return self.store.saving_stats(select)
        prefix = "" if select else "potential_"
        run = self._run_stats()
        return (
            *run,
            *(
                (self._settings.get(prefix + name) or 0) + this_run
                for name, this_run in zip(
                    ("time_saved", "time_all", "tests_saved", "tests_all"), run
                )
            ),
        )

    def setting(self, name):
        """A project-wide value, as the plan brought it (or as this run set it)."""
        return self._settings.get(name)

    def set_setting(self, name, value):
        self._settings[name] = value
        self._report({"fact": "set", "name": name, "value": value})


def get_test_execution_class_name(node_id):
    if len(node_id.split("::")) > 2:
        return node_id.split("::")[1]
    return None


def get_test_execution_module_name(node_id):
    return node_id.split("::")[0]


@lru_cache(1000)
def cached_relpath(path, basepath):
    return os.path.relpath(path, basepath).replace(os.sep, "/")


# coverage 7.10+ defaults to the sys.monitoring core on CPython 3.14+. That core
# doesn't support dynamic contexts: sys.monitoring disables a line event once the
# line has been recorded, so a line executed by several tests of one batch is
# attributed to the first test only and the other tests lose the dependency.
# testmon relies on contexts_by_lineno, so it needs the C tracer.
COVERAGE_CORE = "ctrace"


def force_context_capable_core(cov: Coverage):
    try:
        cov.set_option("run:core", COVERAGE_CORE)
    except CoverageException:
        # coverage < 7.10 has no core option and never defaults to sys.monitoring.
        pass


class TestmonCollector:
    coverage_stack: [Coverage] = []

    def __init__(
        self,
        rootdir,
        testmon_labels=None,
        cov_plugin=None,
        source_tree=None,
    ):  # TODO remove cov_plugin
        try:
            from testmon.testmon_core import (  # pylint: disable=import-outside-toplevel
                Testmon as UberTestmon,
            )

            TestmonCollector.coverage_stack: [Coverage] = UberTestmon.coverage_stack
        except ImportError:
            pass
        if testmon_labels is None:
            testmon_labels = {"singleprocess"}
        self.rootdir = rootdir
        self.import_graph = ImportGraph(rootdir, source_tree)
        self.testmon_labels = testmon_labels
        self.cov: Coverage = None
        self.sub_cov_file = None
        self.cov_plugin: CovPlugin = cov_plugin
        self._test_name = None
        self._next_test_name = None
        self.batched_test_names = set()
        self._own_lines = {}
        self.check_stack = []
        self.is_started = False
        self._interrupted_at = None
        # Set when another collector was measuring as this one took over (testmon's own suite:
        # a session started by a test). Only one coverage can trace at a time, so this one
        # measures for the outer ones too: `own_include` tells its files from theirs.
        self.own_include = None
        self.outer_cov = None
        self.foreign_covs = []

    def start_cov(self):
        if not self.cov._started:
            TestmonCollector.coverage_stack.append(self.cov)
            self.cov.start()

    def stop_cov(self):
        if self.cov is None:
            return
        assert self.cov in TestmonCollector.coverage_stack
        if TestmonCollector.coverage_stack:
            while TestmonCollector.coverage_stack[-1] != self.cov:
                cov = TestmonCollector.coverage_stack.pop()
                cov.stop()
        if self.cov._started:
            self.cov.stop()
            TestmonCollector.coverage_stack.pop()
        if TestmonCollector.coverage_stack:
            TestmonCollector.coverage_stack[-1].start()

    def setup_coverage(self, subprocess=False):
        # Before the coverage of this session's pytest-cov joins the stack.
        outer_stack = list(TestmonCollector.coverage_stack)
        own_cov_plugin = (
            self.cov_plugin.cov_controller.cov
            if self.cov_plugin and self.cov_plugin._started
            else None
        )
        self.foreign_covs = [
            cov
            for cov in foreign_coverages()
            if cov is not own_cov_plugin and cov not in outer_stack
        ]
        params = {
            "include": [os.path.join(self.rootdir, "*")],
            "omit": {
                os.path.join(value, "*")
                for key, value in sysconfig.get_paths().items()
                if key.endswith("lib")
            },
        }
        if self.cov_plugin and self.cov_plugin._started:
            cov = self.cov_plugin.cov_controller.cov
            TestmonCollector.coverage_stack.append(cov)
            if cov.config.source:
                params["include"] = list(
                    set(
                        [os.path.join(self.rootdir, "*")]
                        + [
                            os.path.join(os.path.abspath(source), "*")
                            for source in cov.config.source
                        ]
                    )
                )
            elif cov.config.run_include:
                params["include"] = list(
                    set(cov.config.run_include + params["include"])
                )
            # params["omit"] = cov.config.run_omit
            if cov.config.branch:
                raise TestmonException(
                    "testmon doesn't support simultaneous run with pytest-cov when "
                    "branch coverage is on. Please disable branch coverage."
                )
        if subprocess:
            self.setup_subprocess(params["include"])
        outer_include = [
            pattern
            for cov in outer_stack + self.foreign_covs
            for pattern in outer_patterns(cov)
        ]
        if outer_include:
            self.own_include = list(params["include"])
            # A foreign one needs no help: coverage.py resumes it whenever this one stops.
            self.outer_cov = outer_stack[-1] if outer_stack else None
            params["include"] = list(set(self.own_include + outer_include))
        self.cov = Coverage(data_file=self.sub_cov_file, config_file=False, **params)
        self.cov._warn_no_data = False
        force_context_capable_core(self.cov)
        if TestmonCollector.coverage_stack:
            TestmonCollector.coverage_stack[-1].stop()

        self.start_cov()

    def start_testmon(self, test_name, next_test_name=None, own=None):
        """own: (file, line) in the body of the test's function, see own_line."""
        self._next_test_name = next_test_name
        if own:
            self._own_lines[test_name] = own

        self.batched_test_names.add(test_name)
        if self.cov is None:
            self.setup_coverage()

        self.start_cov()
        self._test_name = test_name
        self.cov.switch_context(test_name)
        self.check_stack = TestmonCollector.coverage_stack.copy()

    def discard_current(self):
        self._interrupted_at = self._test_name

    def get_batch_coverage_data(self):
        if self.check_stack != TestmonCollector.coverage_stack:
            pytest.exit(
                (
                    "Exiting pytest!!!! This test corrupts Testmon.coverage_stack:"
                    f" {self._test_name} {self.check_stack},"
                    f" {TestmonCollector.coverage_stack}"
                ),
                returncode=3,
            )

        nodes_files_lines = {}

        if self.cov and (
            len(self.batched_test_names) >= TEST_BATCH_SIZE
            or self._next_test_name is None
            or self._interrupted_at
        ):
            self.cov.stop()
            with self.outer_measuring():
                nodes_files_lines, lines_data = self.get_nodes_files_lines(
                    dont_include=self._interrupted_at
                )
                self.forward_lines(lines_data)

            self.cov.erase()
            self.cov.start()
            self.batched_test_names = set()
        return nodes_files_lines

    def nodes_imports(self, nodes_files_lines):
        return self.import_graph.nodes_imports(nodes_files_lines)

    def module_index(self, nodes_files_lines):
        """The project modules this process imported, for the names the tests of a
        batch read (see testmon.imports.NameGraph); None between batches."""
        return self.import_graph.index() if nodes_files_lines else None

    def forward_lines(self, lines_data):
        """Give every coverage this one took over from the lines of the files it measures."""
        stack = TestmonCollector.coverage_stack
        if stack and stack[-1] == self.cov:
            for cov in stack[:-1] + self.foreign_covs:
                cov.get_data().add_lines(
                    {
                        file: lines
                        for file, lines in lines_data.items()
                        if should_include(cov, file)
                    }
                )

    @contextmanager
    def outer_measuring(self):
        """While this collector is stopped, the one it took over from measures again."""
        outer = self.outer_cov
        if outer is None or outer._started:
            yield
            return
        outer.start()
        try:
            yield
        finally:
            outer.stop()

    def is_own(self, file):
        return self.own_include is None or any(
            fnmatch.fnmatchcase(file, pattern) for pattern in self.own_include
        )

    def get_nodes_files_lines(self, dont_include):
        cov_data: CoverageData = self.cov.get_data()
        files = cov_data.measured_files()
        nodes_files_lines = {}
        files_lines = {}
        for file in files:
            if not self.is_own(file):  # measured for an outer collector only
                files_lines[file] = set(cov_data.lines(file) or ())
                continue
            relfilename = cached_relpath(file, self.rootdir)

            contexts_by_lineno = cov_data.contexts_by_lineno(file)

            for lineno, contexts in contexts_by_lineno.items():
                for context in contexts:
                    nodes_files_lines.setdefault(context, {}).setdefault(
                        relfilename, set()
                    ).add(lineno)
                    files_lines.setdefault(file, set()).add(lineno)
        nodes_files_lines.pop(dont_include, None)
        self.batched_test_names.discard(dont_include)
        nodes_files_lines.pop("", None)
        for test_name in self.batched_test_names:
            if home_file(test_name) not in nodes_files_lines.setdefault(test_name, {}):
                nodes_files_lines[test_name].setdefault(home_file(test_name), {1})
            own = self._own_lines.pop(test_name, None)
            if own:
                nodes_files_lines[test_name].setdefault(own[0], set()).add(own[1])
        return nodes_files_lines, files_lines

    def close(self):
        if self.cov is None:
            return
        assert self.cov in TestmonCollector.coverage_stack
        if TestmonCollector.coverage_stack:
            while TestmonCollector.coverage_stack[-1] != self.cov:
                cov = TestmonCollector.coverage_stack.pop()
                cov.stop()
        if self.cov._started:
            self.cov.stop()
            with self.outer_measuring():
                # What ran since the last batch: the session's finish, mostly.
                cov_data = self.cov.get_data()
                self.forward_lines(
                    {
                        file: set(cov_data.lines(file) or ())
                        for file in cov_data.measured_files()
                    }
                )
            TestmonCollector.coverage_stack.pop()
        if self.sub_cov_file:
            os.remove(self.sub_cov_file + "_rc")
            os.environ.pop("COVERAGE_CORE", None)
        os.environ.pop("COVERAGE_PROCESS_START", None)
        self.cov = None
        if TestmonCollector.coverage_stack:
            TestmonCollector.coverage_stack[-1].start()

    def setup_subprocess(self, includes):
        # This can be redone to use functionality from pytest-cov
        if not os.path.exists(".tmontmp"):
            os.makedirs(".tmontmp")
        self.sub_cov_file = os.path.abspath(
            ".tmontmp/.testmoncoverage" + str(random.randint(0, 1000000))
        )
        with open(self.sub_cov_file + "_rc", "w", encoding="utf-8") as subprocess_rc:
            rc_content = textwrap.dedent(
                """\
                    [run]
                    data_file = {}
                    include = {}
                    parallel=True
                    """
            ).format(
                self.sub_cov_file,
                "\n ".join(includes),
            )
            subprocess_rc.write(rc_content)
        os.environ["COVERAGE_PROCESS_START"] = self.sub_cov_file + "_rc"
        os.environ["COVERAGE_CORE"] = COVERAGE_CORE


def eval_environment(environment, **kwargs):
    if not environment:
        return ""

    def md5(string):
        return hashlib.md5(string.encode()).hexdigest()

    eval_globals = {"os": os, "sys": sys, "hashlib": hashlib, "md5": md5}
    eval_globals.update(kwargs)

    try:
        return str(eval(environment, eval_globals))
    except Exception as error:  # pylint: disable=broad-except
        return repr(error)


def process_result(result):
    failed = any(r.outcome == "failed" for r in result.values())
    duration = sum(value.duration for value in result.values())
    return {"failed": failed, "duration": duration}
