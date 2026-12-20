"""Where test results are kept, behind two methods.

    plan(question) -> Plan   which tests to run; the pytest run waits for the answer
    report(facts)            what the run found out; nobody waits for an answer

A question is the environment and the source tree. A fact is a dict with its kind in
"fact" and plain values:

    run        "environment": (name, python version, packages), "metadata": {...}
    collected  "files": {test file: (names of the tests found in it, whether all of them)}
    results    "tests": {test name: DepsNOutcomes}, "dependency_sets": {digest: the
               dependency records that the tests naming it in "dependency_set" share}
    finish     "duration", "select", and the counts of the savings line
    set        "name", "value": a project-wide value

The stores:

    CallsStore   the calls of db.DB behind the two methods: the local .testmondata, in
                 process, and a testmon.net that does not have protocol 2
    RemoteStore  protocol 2 of testmon.net (testmon/codec.py has its messages): one
                 question, the evidence the server asks for (`refine`), and a Sender
                 that hands the facts over beside the tests
"""

import http.client
import json
import os
import struct
import threading
import time
import xmlrpc.client
import zlib

from collections import deque
from xml.parsers.expat import ExpatError

from testmon import codec
from testmon import TESTMON_VERSION
from testmon.codec import AFFECTED, COLLECT, FAILED, RUN_ALL, SKIP, STABLE
from testmon.common import get_logger
from testmon.process_code import Module, get_files_shas, methods_to_checksums

logger = get_logger(__name__)

# Whatever a call to testmon.net can fail with: no connection, a reset, a timeout, TLS, a proxy
# that refuses (all OSError), an HTTP error such as 502 or a server-side exception
# (xmlrpc.client.Error), a broken or non-XML response, a broken gzip response (zlib.error,
# EOFError; a bad header is an OSError).
REMOTE_ERRORS = (
    OSError,
    xmlrpc.client.Error,
    http.client.HTTPException,
    ExpatError,
    zlib.error,
    EOFError,
)

PLAN_BUDGET = 15  # seconds a run waits for its plan before it uses .testmondata
EXIT_BUDGET = 10  # seconds a run waits at its end for the facts to be handed over
NO_PLAN_EXIT_BUDGET = 1  # the same, when the server gave no plan and took no fact
BATCH_BYTES = 128 * 1024  # a batch of facts is sent when its columns have this much
BATCH_SECONDS = 1  # or when its first fact is this old
# Seconds before a batch without an answer is repeated: at first, and at most.
FIRST_PAUSE, LONGEST_PAUSE = 0.5, 30
ENDING_PAUSE = 0.5  # the longest pause while the run waits for its end
REFUSALS = 3  # faults of the server after which a batch is given up
# With at most this many changed files, their blocks go with the question.
BLOCKS_UP_FRONT = 100
BLOCKS_PER_RUN = 300  # files whose blocks a run sends because the server wants them
NO_PROTOCOL_2_FOR = 24 * 3600  # seconds until a server without plan is asked again
RACY_NS = 2_000_000_000  # a file this close to the state's save may have changed unseen

# Beside .testmondata: what the next run on this machine starts from, and the batches
# that were not handed over (the next run sends them).
STATE_SUFFIX = "-tmnet"
SPOOL_SUFFIX = "-tmnet-spool"
SPOOL_BYTES = 32 * 1024**2  # more than this is not kept for a server that takes nothing


class NotSupported(Exception):
    """The server does not have protocol 2: its calls are those of db.DB."""


def home_file(test_execution_name):
    return test_execution_name.split("::", 1)[0]


def is_python_file(file_path):
    return file_path[-3:] == ".py"


def unmatched_file(filename):
    """A dependency that forces a rerun regardless of the next file contents."""
    return {
        "filename": filename,
        "method_checksums": methods_to_checksums(["0match"]),
        "mtime": None,
        "fsha": None,
    }


def not_run_yet(test_names):
    """Records for tests without a result: their fingerprint matches no file, so they run."""
    return {
        test_name: {"deps": (unmatched_file(home_file(test_name)),)}
        for test_name in test_names
        if is_python_file(home_file(test_name))
    }


# A file whose known tests are all stable is not collected, so a test that a change added
# to it would not be found. Where the tests are known by name (CallsStore), pytest's
# collection of a file is therefore recorded like a test, `<file>::<collected>`, with one
# fingerprint: the checksum of the whole file (Module.file_checksum). Any change of the
# file's code affects the record, and the file is collected: in every environment, and
# whichever run judged the change. testmon.net of protocol 2 keeps the list of tests of
# each version of a file instead.
COLLECTED = "::<collected>"


def collected_record(filename):
    return filename + COLLECTED


def collected_file(test_name):
    """The file, if the name is the record of its collection; else None."""
    return test_name[: -len(COLLECTED)] if test_name.endswith(COLLECTED) else None


def with_plain_dependencies(tests, dependency_sets):
    """The results with the records of each test's dependency set among its own: for a
    storage that does not keep sets."""
    if not dependency_sets:
        return tests
    plain = {}
    for name, outcome in tests.items():
        plain[name] = outcome = dict(outcome)
        digest = outcome.pop("dependency_set", None)
        if digest:
            outcome["deps"] = [*outcome["deps"], *dependency_sets[digest]]
    return plain


def collect_mhashes(source_tree, new_changed_file_data):
    files_mhashes = {}
    for filename in new_changed_file_data:
        module = source_tree.get_file(filename)
        files_mhashes[filename] = module.method_checksums if module else None
    return files_mhashes


class Question:  # pylint: disable=too-few-public-methods
    """What `plan` is asked: which tests to run in this environment, on this source tree."""

    def __init__(self, environment, source_tree, metadata=None, explicit_files=()):
        self.environment = environment  # (name, python version, packages)
        self.source_tree = source_tree
        self.metadata = metadata or {}  # client version, git heads, CI
        # The files pytest was started for. It collects them whatever the plan says,
        # so the plan has to say which of their tests to run.
        self.explicit_files = set(explicit_files)


def file_statuses(tests):
    """{test file: status} from {test name: (state, duration)} of all its known tests."""
    stable, to_run = set(), set()
    for name, (state, _) in tests.items():
        (stable if state == STABLE else to_run).add(home_file(name))
    return {
        **dict.fromkeys(stable - to_run, SKIP),
        **dict.fromkeys(stable & to_run, COLLECT),
        **dict.fromkeys(to_run - stable, RUN_ALL),
    }


class CallsStore:  # pylint: disable=too-many-instance-attributes
    """The calls of db.DB behind plan and report.

    `database` is the local db.DB, or testmon_core.RemoteDB for a testmon.net without
    protocol 2. The calls and their order are those the plugin made before the two
    methods existed. A failed call raises what the database raises.
    """

    def __init__(self, database, rootdir, source_tree=None):
        self.database = database
        self.rootdir = rootdir
        self.source_tree = source_tree  # for the checksum of a file that was collected
        self.exec_id = None
        self.packages_changed = False
        self.files_of_interest = []
        self.keeps_dependency_sets = False
        # The files whose version on disk was collected before; None until `plan` tells.
        self.recorded = None

    def open(self, environment, metadata=None):
        """Open the execution (the environment of a local database); what the calls name."""
        if self.exec_id is None:
            name, python_version, packages = environment
            result = self.database.initiate_execution(
                name, packages, python_version, metadata or {}
            )
            self.exec_id = result["exec_id"]
            self.packages_changed = result["packages_changed"]
            self.files_of_interest = result["filenames"]
            # A testmon.net from before dependency sets gets plain dependencies.
            self.keeps_dependency_sets = bool(result.get("dependency_sets"))
            if hasattr(self.database, "use"):
                self.database.use(result)
        return self.exec_id

    def plan(self, question):
        database, tree = self.database, question.source_tree
        self.source_tree = tree
        self.open(question.environment, question.metadata)
        files_fshas = {}
        for filename in self.files_of_interest:
            module = tree.get_file(filename)
            if module:
                files_fshas[filename] = module.fs_fsha

        files_mhashes = {}
        while True:
            # Compare the fshas from disk to the fshas in the database and get files
            # where the fsha is not in database.
            unknown = database.fetch_unknown_files(files_fshas, self.exec_id)

            # Get the mhashes for the files from above
            files_mhashes.update(
                collect_mhashes(tree, [f for f in unknown if f not in files_mhashes])
            )
            # Reading a file for its mhashes shows if it changed since git was asked for
            # its fsha. The storage keeps its verdict under the fsha, so it must get the
            # fsha of what was read; it may then see other files as unknown.
            if not take_fshas_of_what_was_read(tree, files_fshas, unknown):
                break

        affected = set(
            database.determine_tests(
                self.exec_id,
                {filename: files_mhashes[filename] for filename in unknown},
            )["affected"]
        )
        plan = codec.Plan()
        plan.all_files = set(database.filenames(self.exec_id))
        # This store knows every test by name: the stable ones are deselected by name.
        plan.stable = {}
        states = {}
        # Everything the selection needs is read here, while a failure of testmon.net still
        # means falling back; a later, lenient read would return "no tests failed".
        self.recorded = set()
        for name, outcome in database.all_test_executions(self.exec_id).items():
            if collected_file(name) is not None:
                if name not in affected:
                    self.recorded.add(collected_file(name))
                continue
            duration = outcome.get("duration") or 0
            if name in affected:
                state = AFFECTED
            else:
                state = FAILED if outcome["failed"] else STABLE
            states[name] = (state, duration)
            plan.known_tests += 1
            plan.known_seconds += duration
            if state == STABLE:
                plan.stable[name] = duration
                plan.stable_tests += 1
                plan.stable_seconds += duration
            else:
                plan.tests[name] = (state, duration)
        plan.files = file_statuses(states)
        for file, status in plan.files.items():
            # Its code changed since it was collected: a test may have been added.
            if status == SKIP and file not in self.recorded:
                plan.files[file] = COLLECT
        plan.packages_changed = self.packages_changed
        plan.new_store = bool(getattr(database, "file_created", False))
        last_notice = database.fetch_attribute("last_survey_notification_date")
        if last_notice:
            plan.settings["last_survey_notification_date"] = last_notice
        if hasattr(database, "lenient"):
            database.lenient = True  # from here on the pytest run must go on
        return plan

    def report(self, facts):
        for fact in facts:
            kind = fact["fact"]
            if kind == "run":
                self.open(fact["environment"], fact.get("metadata"))
            elif kind == "collected":
                self._collected(fact["files"])
            elif kind == "results":
                self._results(fact["tests"], fact.get("dependency_sets") or {})
            elif kind == "finish":
                self.database.finish_execution(
                    self.exec_id, fact.get("duration"), fact.get("select", True)
                )
            elif kind == "set":
                self.database.write_attribute(fact["name"], fact["value"])

    def _results(self, tests, dependency_sets):
        if not dependency_sets:
            self.database.insert_test_file_fps(tests, self.exec_id)
        elif self.keeps_dependency_sets:
            self.database.insert_test_file_fps(tests, self.exec_id, dependency_sets)
        else:
            self.database.insert_test_file_fps(
                with_plain_dependencies(tests, dependency_sets), self.exec_id
            )

    def _collected(self, files):
        """Record the tests that were found and are not known, so that they are affected
        until they run. Where the list of a file is whole, forget its other tests, and
        record that this version of the file was collected."""
        found = {name for names, _ in files.values() for name in names}
        stored = set(self.database.all_test_executions(self.exec_id))
        collections = {name for name in stored if collected_file(name) is not None}
        known = stored - collections
        records = {**not_run_yet(found - known), **self._collections(files)}
        if records:
            self.database.insert_test_file_fps(records, self.exec_id)
        self.database.delete_test_executions(
            [
                name
                for name in known - found
                if files.get(home_file(name), (None, False))[1]
            ]
            + [
                name
                for name in collections
                if not os.path.exists(os.path.join(self.rootdir, collected_file(name)))
            ],
            self.exec_id,
        )

    def _collections(self, files):
        """The records of the files that were collected as a whole and have none of the
        version on disk."""
        records = {}
        for file, (names, complete) in files.items():
            if not (names and complete) or self.source_tree is None:
                continue
            if self.recorded is not None and file in self.recorded:
                continue
            # A file that is gone comes with the tests to keep: it was not collected.
            if not os.path.exists(os.path.join(self.rootdir, file)):
                continue
            module = self.source_tree.get_file(file)
            if not module or not module.blocks:  # a syntax error
                continue
            records[collected_record(file)] = {
                "deps": [
                    {
                        "filename": file,
                        "mtime": module.mtime,
                        "fsha": module.fs_fsha,
                        "method_checksums": [module.file_checksum],
                    }
                ],
                "duration": 0.0,
                "failed": False,
            }
            if self.recorded is not None:
                self.recorded.add(file)
        return records

    def saving_stats(self, select):
        return self.database.fetch_saving_stats(self.exec_id, select)

    def close(self):
        self.database.close()


def take_fshas_of_what_was_read(source_tree, files_fshas, filenames):
    """Update files_fshas for the files that changed since git was asked; True if any."""
    changed = False
    for filename in filenames:
        module = source_tree.get_file(filename)
        fsha = module.fs_fsha if module else None
        if files_fshas.get(filename) != fsha:
            changed = True
            if fsha is None:
                del files_fshas[filename]
            else:
                files_fshas[filename] = fsha
    return changed


#
# Protocol 2
#
class State:
    """What a run with testmon.net leaves for the next run on this machine: a JSON file.

    checkout   {path: fsha} of the last run whose checkout the server got: the next
               question sends only what differs from it
    more       paths to look at beyond the Python files git tracks: files a result depends on
    files      {path: [fsha, size, mtime in ns]} of the files that git does not vouch for:
               a file with the same size and time is not read again
    legacy     {url: until when the server is taken to have no protocol 2}
    """

    def __init__(self, path):
        self.path = path
        self.data = {}
        self.saved_ns = 0
        try:
            self.saved_ns = os.stat(path).st_mtime_ns
            with open(path, encoding="utf-8") as file:
                data = json.load(file)
            if isinstance(data, dict) and data.get("version") == 1:
                self.data = data
        except (OSError, ValueError):
            pass

    def get(self, key, default):
        value = self.data.get(key)
        return value if isinstance(value, type(default)) else default

    def save(self, **values):
        self.data.update(values, version=1)
        temporary = f"{self.path}.{os.getpid()}"
        try:
            with open(temporary, "w", encoding="utf-8") as file:
                json.dump(self.data, file, separators=(",", ":"))
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.debug("%r: the state of this run is not kept", exc)


def read_checkout(tree, state, more=()):
    """({path: fsha}, {path: (size, mtime in ns)}) of the files a test may depend on: the
    Python files git tracks, those the state names, and `more`. Only a file that neither
    git nor the state vouches for is read; the second dict has what such a file looked
    like before it was read."""
    index = get_files_shas(tree.rootdir)
    seen = state.get("files", {})
    paths = {path for path in (*index, *index.modified) if is_python_file(path)}
    paths.update(state.get("checkout", {}), state.get("more", []), seen, more)
    checkout, stats = {}, {}
    for path in paths:
        if not codec.sendable(path):
            continue
        if path not in index and path not in tree.cache:
            try:
                stat = os.stat(os.path.join(tree.rootdir, path))
            except OSError:
                continue
            stats[path] = (stat.st_size, stat.st_mtime_ns)
            if (
                path in seen
                and tuple(seen[path][1:]) == stats[path]
                and stat.st_mtime_ns < state.saved_ns - RACY_NS
            ):
                # Unchanged by size and time since the state has its fsha: not read now.
                tree.cache[path] = Module(
                    mtime=stat.st_mtime,
                    ext=os.path.splitext(path)[1][1:],
                    fs_fsha=seen[path][0],
                    filename=path,
                    rootdir=tree.rootdir,
                )
        try:
            module = tree.get_file(path)
        except (OSError, IndexError):
            continue
        if module and module.fs_fsha:
            checkout[path] = module.fs_fsha
    return checkout, stats


def seen_files(rootdir, fshas, stats):
    """{path: [fsha, size, mtime in ns]} of the files that still look as they did before
    their fsha was taken (`stats`): the next run takes it from here."""
    seen = {}
    for path, before in stats.items():
        try:
            stat = os.stat(os.path.join(rootdir, path))
        except OSError:
            continue
        if path in fshas and (stat.st_size, stat.st_mtime_ns) == before:
            seen[path] = [fshas[path], *before]
    return seen


class RemoteStore:  # pylint: disable=too-many-instance-attributes
    """testmon.net over protocol 2.

    `proxy` is an xmlrpc proxy of the server. `connect(path, timeout)` makes one more for
    a path of it: "q" for the question, and "w" for the sender, which then has its own
    connection and thread. Without `connect` (a proxy that tests put in) both calls go
    through `proxy`, in the thread of the caller.
    """

    def __init__(self, proxy, rootdir, datafile, connect=None, url=None):
        self.rootdir = rootdir
        self.url = url
        self.run = os.urandom(8).hex()  # the id of the run; the client makes it
        self.state = State(datafile + STATE_SUFFIX)
        self._proxy = proxy
        self._asker = connect("q", PLAN_BUDGET) if connect else proxy
        self.sender = Sender(
            self.run,
            (lambda: connect("w", None)) if connect else (lambda: proxy),
            datafile + SPOOL_SUFFIX,
            threaded=connect is not None,
        )
        self.environment = None
        self.metadata = {}
        self.tree = None
        self.fshas = {}  # the checkout, as {path: fsha}
        self._stats = {}
        self.checkout = {}  # the same as {path: key}, as it was sent
        self.base = None  # the checkout of the state, if the question was a difference
        self.answer = None  # the plan that was taken
        self.sent_blocks = set()
        self.result_files = set()
        self.plan_seconds = None
        self._unreached = False
        self._collect = set()

    def plan(self, question):
        """One question; and, if the server needs blocks or misses files, the evidence
        for a better plan.

        Raises NotSupported for a server without protocol 2, and what the connection
        raises if no plan comes within PLAN_BUDGET.
        """
        started = time.monotonic()
        self.environment, self.metadata = question.environment, question.metadata
        self.tree = question.source_tree
        self._collect = question.explicit_files
        if self.state.get("legacy", {}).get(self.url or "", 0) > time.time():
            raise NotSupported()
        self.fshas, self._stats = read_checkout(self.tree, self.state, self._collect)
        if self.state.get("base", False):
            self.base = {
                path: codec.version_key(fsha)
                for path, fsha in self.state.get("checkout", {}).items()
            }
        changed = [
            path
            for path, fsha in self.fshas.items()
            if self.base is not None and self.base.get(path) != codec.version_key(fsha)
        ]
        blocks_of = set(changed if len(changed) <= BLOCKS_UP_FRONT else ())
        plan = self._ask(blocks_of, started)
        if plan.unknown_base:
            self.base = None
            plan = self._ask(blocks_of, started)
        if not plan.complete:
            # Safe as it is: what the server could not judge is to run. With the blocks
            # it asks for, and the files it misses, less is.
            more = set(plan.needed)
            for path in plan.missing:
                module = self.tree.get_file(path) if codec.sendable(path) else None
                if module and module.fs_fsha:
                    self.fshas[path] = module.fs_fsha
                    more.add(path)
            if more:
                try:
                    plan = self._refine(plan.ticket, more, blocks_of, started)
                except REMOTE_ERRORS as exc:
                    logger.debug("%r: the first plan of testmon.net is used", exc)
        self.answer = plan
        self.plan_seconds = time.monotonic() - started
        return plan

    def _blocks(self, paths):
        """{path: block checksums} of the files, and the checkout as it is once they
        are read: reading a file for its blocks shows if it changed since git was asked
        for its fsha, and a message names the content the blocks are of."""
        blocks = collect_mhashes(self.tree, sorted(set(paths) & set(self.fshas)))
        take_fshas_of_what_was_read(self.tree, self.fshas, list(blocks))
        blocks = {path: blocks[path] for path in blocks if path in self.fshas}
        return blocks, {
            path: codec.version_key(fsha) for path, fsha in self.fshas.items()
        }

    def _call(self, method, *arguments, started):
        remaining = max(1.0, PLAN_BUDGET - (time.monotonic() - started))
        if isinstance(self._asker, xmlrpc.client.ServerProxy):
            self._asker("transport").timeout = remaining
        try:
            return getattr(self._asker, method)(*arguments)
        except xmlrpc.client.Fault as fault:
            if "is not supported" not in fault.faultString:
                raise
            if self.url:
                legacy = self.state.get("legacy", {})
                legacy[self.url] = time.time() + NO_PROTOCOL_2_FOR
                self.state.save(legacy=legacy)
            raise NotSupported() from fault
        except AttributeError as exc:  # not an xmlrpc proxy: a store without the method
            raise NotSupported() from exc

    def _taken(self, answer, checkout, blocks):
        self.checkout = checkout
        self.sent_blocks.update(blocks)
        try:
            return codec.plan_from(answer, checkout)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            # Not what a plan looks like: as good as no answer.
            raise xmlrpc.client.ResponseError(repr(exc)) from exc

    def _ask(self, blocks_of, started):
        blocks, checkout = self._blocks(blocks_of)
        self.checkout = checkout
        question = codec.question_columns(
            self.environment,
            checkout,
            base=self.base,
            blocks=blocks,
            budget=max(1.0, PLAN_BUDGET - (time.monotonic() - started)),
            client=TESTMON_VERSION,
            collect=self._collect,
            run=self.run,
        )
        return self._taken(
            self._call("plan", question, started=started), checkout, blocks
        )

    def _refine(self, ticket, more, blocks_of, started):
        """The plan again, with the blocks of the files in `more`. The server kept the
        question under `ticket`, so only the evidence goes: the blocks, and the
        files that the question did not name or named with another content."""
        before = self.checkout
        blocks, checkout = self._blocks(more)
        if ticket is not None:
            evidence = codec.evidence_columns(
                files={
                    path: key
                    for path, key in checkout.items()
                    if before.get(path) != key
                },
                blocks=blocks,
            )
            plan = self._taken(
                self._call("refine", ticket, evidence, started=started),
                checkout,
                blocks,
            )
            if not plan.unknown_ticket:
                return plan
        # The server does not have the question any more: all of it again.
        return self._ask(blocks_of | more, started)

    def report(self, facts):
        for fact in facts:
            try:
                self._put(fact)
            except (ValueError, TypeError, OverflowError, KeyError) as exc:
                # Something the messages cannot carry. The run goes on without it.
                logger.debug("%r: a %s fact is not sent", exc, fact.get("fact"))
        self.sender.sent_inline()

    def _put(self, fact):
        """Queue a fact as its message."""
        kind = fact["fact"]
        if kind == "run":
            self.environment = fact["environment"]
            self.metadata = fact.get("metadata") or self.metadata
            self.sender.put(
                codec.run_fact(
                    self.environment,
                    self.checkout,
                    # A difference only from a checkout the server just had.
                    base=None if self.answer is None else self.base,
                    client=TESTMON_VERSION,
                    git_heads="\n".join(self.metadata.get("git_heads") or ()),
                    ci=self.metadata.get("ci"),
                )
            )
            self._put_blocks(self.sent_blocks)
        elif kind == "collected":
            files = {
                path: (list(filter(codec.sendable, names)), complete)
                for path, (names, complete) in fact["files"].items()
                if codec.sendable(path)
            }
            self.sender.put(codec.collected_fact(files, self._versions(files)))
        elif kind == "results":
            # The messages have no dependency sets: the batch names each fingerprint once.
            tests = {
                name: outcome
                for name, outcome in with_plain_dependencies(
                    fact["tests"], fact.get("dependency_sets") or {}
                ).items()
                if codec.sendable(name)
                and all(codec.sendable(dep["filename"]) for dep in outcome["deps"])
            }
            self.result_files.update(
                dep["filename"] for outcome in tests.values() for dep in outcome["deps"]
            )
            self.sender.put(codec.results_fact(tests))
        elif kind == "finish":
            self._put_blocks(self._wanted()[:BLOCKS_PER_RUN])
            self.sender.put(
                codec.finish_fact(
                    fact.get("duration"),
                    **{
                        key: fact[key]
                        for key in fact
                        if key not in ("fact", "duration")
                    },
                    plan_ms=None
                    if self.plan_seconds is None
                    else int(self.plan_seconds * 1000),
                )
            )
        elif kind == "set":
            self.sender.put(codec.set_fact(fact["name"], fact["value"]))

    def _versions(self, paths):
        """{path: key} of the content the files were collected from, as far as known:
        the server keeps the list of a file's tests for that version."""
        versions = {}
        for path in paths:
            module = self.tree.get_file(path) if self.tree is not None else None
            if module is not None and module.fs_fsha:
                versions[path] = codec.version_key(module.fs_fsha)
        return versions

    def _wanted(self):
        if self.answer is None:
            return []
        return sorted(self.answer.wanted - self.sent_blocks)

    def _put_blocks(self, paths):
        """The blocks of file versions the server has not seen, of the content the
        checkout names."""
        if self.tree is None or self.answer is None:
            return
        files_checksums = {}
        for path in set(paths) & self.answer.wanted:
            module = self.tree.get_file(path)
            if module is None:
                continue
            checksums = (
                module.method_checksums
            )  # reads the file, if it was not read yet
            if codec.version_key(module.fs_fsha) == self.checkout.get(path):
                files_checksums[path] = checksums
        self.sent_blocks.update(paths)
        if files_checksums:
            self.sender.put(codec.blocks_fact(files_checksums, self.checkout))

    def no_plan(self):
        """The server gave no plan: at the end of the run it is not waited for long."""
        self._unreached = True

    def abandon(self):
        """The server has no protocol 2: `proxy` stays for its other calls."""
        if self._asker is not self._proxy:
            try:
                self._asker("close")()
            except REMOTE_ERRORS:
                pass

    def close(self):
        """Wait, within a budget, until the facts are handed over; then let go."""
        unreached = self._unreached and not self.sender.sent
        self.sender.flush(NO_PLAN_EXIT_BUDGET if unreached else EXIT_BUDGET)
        if self.tree is not None and (self.checkout or self.result_files):
            # What the next run on this machine starts from. It sends only what differs
            # from this checkout, if the server got it: with the first batch of the run.
            index = get_files_shas(self.rootdir)
            tracked = set(index).union(index.modified)
            values = {
                # Whatever a result depends on that git would not name next time.
                "more": sorted(
                    path
                    for path in self.result_files.union(
                        self.fshas, self.state.get("more", [])
                    )
                    if not (is_python_file(path) and path in tracked)
                    and os.path.exists(os.path.join(self.rootdir, path))
                ),
                "files": seen_files(self.rootdir, self.fshas, self._stats),
            }
            if (self.run, 1) in self.sender.sent:
                values.update(checkout=self.fshas, base=True)
            self.state.save(**values)
        for proxy in {
            id(self._proxy): self._proxy,
            id(self._asker): self._asker,
        }.values():
            try:
                if isinstance(proxy, xmlrpc.client.ServerProxy):
                    proxy("close")()  # attribute access would be a remote call
                else:
                    proxy.close()
            except REMOTE_ERRORS:
                pass


class Sender:  # pylint: disable=too-many-instance-attributes
    """Hands the facts of a run over to testmon.net: report(run, seq, facts).

    The facts are sent in batches, by size or after a second, in the order they came. A
    batch is repeated with its seq until the server answers: "ok" (it has the batch,
    also from an earlier attempt), "later" (repeat it after a pause) or "stop" (it takes
    no facts: everything is dropped). A batch that the server answers with a fault
    REFUSALS times, or that cannot be sent at all, is given up, so that it does not
    hold the others. What is not handed over when the run ends goes to a spool file,
    and the next run on this machine sends it first.

    With `threaded` the batches are sent by a thread of their own, over the connection
    that `connect()` makes there; the pytest run only waits in flush().
    """

    def __init__(self, run, connect, spool_path, threaded=True):
        self.run = run
        self.sent = set()  # (run, seq) of the batches the server answered "ok" for
        self.stopped = False
        self._connect = connect
        self._spool_path = spool_path
        self._threaded = threaded
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._wake = threading.Event()  # there is something to do
        self._ending = threading.Event()  # the run ends: no long pause before a repeat
        self._facts = []  # of the batch being formed
        self._bytes = 0
        self._since = None
        self._seq = 0
        self._batches = deque()  # (run, seq, facts), formed and not handed over yet
        self._closing = False
        self._abandoned = False
        self._thread = None
        self._proxy = None
        self._started = False
        self._refused = 0  # faults for the batch that is being sent

    def _foreign(self):
        """In a process forked from the one of the run (a test did it): its thread and its
        locks are not ours, and the parent sends the facts."""
        return os.getpid() != self._pid

    def put(self, fact):
        if self._foreign() or self.stopped:
            return
        with self._lock:
            self._facts.append(fact)
            self._bytes += sum(
                len(value) for value in fact.values() if isinstance(value, (bytes, str))
            )
            if self._since is None:
                self._since = time.monotonic()
            if self._bytes >= BATCH_BYTES:
                self._form()
        if self._threaded:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._work, name="testmon-sender", daemon=True
                )
                self._thread.start()
            self._wake.set()

    def _form(self):
        """Make a batch of the facts that wait (with the lock held)."""
        if self._facts:
            self._seq += 1
            self._batches.append((self.run, self._seq, self._facts))
            self._facts, self._bytes, self._since = [], 0, None

    def _start(self):
        """Take over what earlier runs could not hand over; it goes first."""
        if self._started:
            return
        self._started = True
        spooled = read_spool(self._spool_path)
        with self._lock:
            self._batches.extendleft(reversed(spooled))

    def _send(self, batch):
        """Hand one batch over; True if the server has it."""
        try:
            if self._proxy is None:
                self._proxy = self._connect()
            answer = self._proxy.report(*batch)
        except xmlrpc.client.Fault as exc:
            # The server got the batch and could not take it.
            self._refused += 1
            logger.debug("%r when sending to testmon.net", exc)
            return self._refused >= REFUSALS and self._give_up(batch)
        except REMOTE_ERRORS as exc:
            logger.debug("%r when sending to testmon.net", exc)
            return False
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("%r: a batch that XML-RPC cannot carry", exc)
            return self._give_up(batch)
        if answer == codec.STOP:
            with self._lock:
                self.stopped = True
                self._batches.clear()
                self._facts = []
            return False
        if answer != codec.OK:
            return False
        with self._lock:
            self.sent.add(batch[:2])
        return self._give_up(batch)

    def _give_up(self, batch):
        """The batch is not sent again, whether the server has it or never will."""
        with self._lock:
            if self._batches and self._batches[0] is batch:
                self._batches.popleft()
        self._refused = 0
        return True

    def _work(self):
        self._start()
        pause = FIRST_PAUSE
        while True:
            with self._lock:
                if self._abandoned or self.stopped:
                    return
                age = None if self._since is None else time.monotonic() - self._since
                if not self._batches and age is not None:
                    if self._closing or age >= BATCH_SECONDS:
                        self._form()
                batch = self._batches[0] if self._batches else None
                if batch is None and self._closing and not self._facts:
                    return
            if batch is None:
                self._wake.wait(None if age is None else max(0.0, BATCH_SECONDS - age))
                self._wake.clear()
            elif self._send(batch):
                pause = FIRST_PAUSE
            elif self._ending.is_set():
                time.sleep(min(pause, ENDING_PAUSE))
            else:
                self._ending.wait(pause)
                pause = min(pause * 2, LONGEST_PAUSE)

    def sent_inline(self):
        """Without a thread: send what there is, now."""
        if self._threaded or self._foreign():
            return
        self._start()
        with self._lock:
            self._form()
        while self._batches and not self.stopped:
            if not self._send(self._batches[0]):
                break

    def flush(self, budget):
        """Wait up to `budget` seconds until everything is handed over. Then give up
        waiting: what is left goes to the spool file."""
        if self._foreign():
            return
        with self._lock:
            self._closing = True
            if not self._threaded:
                self._form()
        if self._threaded and self._thread is not None:
            self._ending.set()
            self._wake.set()
            self._thread.join(budget)
        else:
            self.sent_inline()
        with self._lock:
            self._abandoned = True
            self._form()
            left = list(self._batches)
            self._batches.clear()
        if self._threaded and self._proxy is not None:
            if self._thread is None or not self._thread.is_alive():
                try:
                    self._proxy("close")()  # the sender's own connection
                except REMOTE_ERRORS:
                    pass
        if left and not self.stopped:
            write_spool(self._spool_path, left)
            logger.warning(
                "testmon.net did not take %d batches of results in time. They wait in %s"
                " for the next run.",
                len(left),
                self._spool_path,
            )


def write_spool(path, batches):
    """Append the batches: each as its length and the compressed XML-RPC call. Up to
    SPOOL_BYTES; what does not fit is lost, which costs reruns."""
    try:
        with open(path, "ab") as spool:
            for batch in batches:
                body = zlib.compress(
                    xmlrpc.client.dumps(batch, "report", allow_none=True).encode(), 6
                )
                if spool.tell() + len(body) > SPOOL_BYTES:
                    break
                spool.write(struct.pack("<I", len(body)) + body)
    except OSError as exc:
        logger.debug("%r: %d batches of results are lost", exc, len(batches))


def read_spool(path):
    """The batches of the spool file, which is removed: [(run, seq, facts)]."""
    claimed = f"{path}.{os.getpid()}"
    try:
        os.replace(path, claimed)  # another run that starts now does not send them too
    except OSError:
        return []
    batches = []
    try:
        with open(claimed, "rb") as spool:
            while len(head := spool.read(4)) == 4:
                body = spool.read(struct.unpack("<I", head)[0])
                batches.append(
                    tuple(
                        xmlrpc.client.loads(
                            zlib.decompress(body), use_builtin_types=True
                        )[0]
                    )
                )
    except (OSError, ValueError, zlib.error, ExpatError, struct.error) as exc:
        logger.debug("%r: the rest of %s is dropped", exc, path)
    try:
        os.remove(claimed)
    except OSError:
        pass
    return batches
