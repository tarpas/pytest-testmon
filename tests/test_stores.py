"""Protocol 2 from the client's side: the question, the facts, their sender, and what a run
leaves for the next one. MiniServer stands in for testmon.net."""

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from subprocess import run
from xmlrpc.client import Fault, ServerProxy, dumps, loads

import pytest

from testmon import codec, process_code, stores, testmon_core
from testmon.codec import (
    AFFECTED,
    COLLECT,
    FAILED,
    NOT_JUDGED,
    RUN_ALL,
    SKIP,
    STABLE,
)
from testmon.stores import NotSupported, Question, RemoteStore, Sender, State
from testmon.testmon_core import SourceTree, get_data_file_path

pytest_plugins = ("pytester",)

ENVIRONMENT = ("default", "3.13.1", "pytest 8.3")
RUNS = [pytest.param((), id="single")]
if __import__("importlib.util").util.find_spec("xdist"):
    RUNS.append(pytest.param(("-n", "2"), id="xdist"))


class MiniServer:  # pylint: disable=too-many-instance-attributes
    """A store that speaks protocol 2. It keeps one result per test, judged by the
    versions of the files it depends on (or by their blocks, where it has them), and
    the tests of each version of a test file, as clients listed them."""

    def __init__(self):
        self.results = {}  # test name: (deps as [(path, key, checksums)], failed, duration)
        self.blocks = {}  # (path, key): the block checksums of that version
        self.lists = {}  # (path, key): the tests of that version of the file
        self.checkouts = {}  # digest: checkout
        self.settings = {}
        self.questions = []  # as `plan` got them
        self.supplied = []  # (challenge, evidence) as `supply` got them
        self.kept = {}  # challenge: the question that waits for evidence
        self.batches = []  # (run, seq, [the facts' kinds])
        self.facts = []
        self.answers = []  # what the next calls of report answer, or raise
        self.plan_error = None

    def plan(self, question):
        self.questions.append(question)
        if self.plan_error:
            raise self.plan_error
        answer = self._plan(question)
        if codec.asks_for_evidence(answer):
            answer["challenge"] = bytes([len(self.kept) + 1]) * codec.HASH_BYTES
            self.kept[answer["challenge"]] = question
        return answer

    def supply(self, challenge, evidence):
        self.supplied.append((challenge, evidence))
        if challenge not in self.kept:
            return {"unknown_challenge": True}
        return self._plan(codec.supplied(self.kept[challenge], evidence))

    def _plan(self, question):  # pylint: disable=too-many-locals
        checkout = codec.checkout_from(question, self.checkouts.get)
        if checkout is None:
            return {"unknown_base": True}
        paths = sorted(checkout)
        blocks = {
            **self.blocks,
            **{
                (path, checkout[path]): set(checksums)
                for path, checksums in codec.blocks_from(question, "block_").items()
            },
        }
        statuses = bytearray(len(paths))
        for path, key in blocks:
            if (path, key) not in self.blocks and checkout.get(path) == key:
                statuses[paths.index(path)] |= codec.BLOCKS_WANTED
        missing, by_file = set(), {}
        for name, (deps, failed, duration) in self.results.items():
            state = FAILED if failed else STABLE
            for path, key, checksums in deps:
                version = (path, checkout.get(path))
                if path not in checkout:
                    missing.add(path)
                    state = AFFECTED
                elif checkout[path] != key and version in blocks:
                    if not set(checksums) <= blocks[version]:
                        state = AFFECTED
                elif checkout[path] != key:
                    statuses[paths.index(path)] |= (
                        codec.BLOCKS_WANTED | codec.BLOCKS_NEEDED
                    )
                    state = max(state, NOT_JUDGED) if state != AFFECTED else state
            if codec.file_of(name) in checkout:
                by_file.setdefault(codec.file_of(name), {})[name] = (state, duration)
        named, expected = {}, {}
        collect = set(codec.unpack_strings(question.get("collect", b"")))
        known = stable_tests = 0
        for path, tests in by_file.items():
            listed = self.lists.get((path, checkout[path]))
            if listed is not None:
                tests = {name: tests.get(name, (AFFECTED, 0.0)) for name in listed}
            stable = [name for name, (state, _) in tests.items() if state == STABLE]
            to_run = sorted(
                (name, state, duration)
                for name, (state, duration) in tests.items()
                if state != STABLE
            )
            known, stable_tests = known + len(tests), stable_tests + len(stable)
            index = paths.index(path)
            if not stable:
                statuses[index] |= RUN_ALL if tests else 0
            elif not to_run and listed is not None and path not in collect:
                statuses[index] |= SKIP
            elif listed is not None:
                statuses[index] |= COLLECT
                named[index] = to_run
                expected[index] = codec.names_digest(path, stable)
            else:
                statuses[index] |= COLLECT
                named[index] = sorted(
                    (name, state, duration) for name, (state, duration) in tests.items()
                )
        return codec.plan_columns(
            statuses,
            named,
            expected,
            paths=paths,
            missing=codec.pack_strings(sorted(missing)),
            known_tests=known,
            stable_tests=stable_tests,
            known_files=len(
                {path for deps, _, _ in self.results.values() for path, _, _ in deps}
            ),
            settings=self.settings,
        )

    def report(self, run, seq, facts):
        answer = self.answers.pop(0) if self.answers else codec.OK
        if isinstance(answer, Exception):
            raise answer
        if answer != codec.OK:
            return answer
        if (run, seq) in [batch[:2] for batch in self.batches]:
            return codec.OK
        self.batches.append((run, seq, [fact["fact"] for fact in facts]))
        self.facts.extend(facts)
        for fact in facts:
            if fact["fact"] == "run":
                checkout = codec.checkout_from(fact, self.checkouts.get)
                if checkout is not None:
                    self.checkouts[codec.checkout_digest(checkout)] = checkout
            elif fact["fact"] == "blocks":
                for version, checksums in codec.blocks_of_fact(fact).items():
                    self.blocks[version] = set(checksums)
            elif fact["fact"] == "collected":
                for path, (names, complete, key) in codec.collected_from(fact).items():
                    for name in names:
                        self.results.setdefault(
                            name, ([(path, b"never", [])], False, 0.0)
                        )
                    if complete and key:
                        self.lists.setdefault((path, key), set()).update(names)
            elif fact["fact"] == "results":
                fingerprints, tests = codec.results_from(fact)
                for name, duration, failed, _, deps in tests:
                    self.results[name] = (
                        [fingerprints[index] for index in deps],
                        failed,
                        duration,
                    )
            elif fact["fact"] == "set":
                self.settings[fact["name"]] = fact["value"]
        return codec.OK

    def kinds(self):
        return [kind for _, _, kinds in self.batches for kind in kinds]

    def close(self):
        pass


def git(directory, *args):
    options = (
        "user.name=testmon",
        "user.email=tests@testmon.org",
        "commit.gpgsign=false",
    )
    command = ["git"]
    for option in options:
        command += ["-c", option]
    run(command + list(args), cwd=directory, check=True, capture_output=True)


class Project:
    """A directory and the server its runs talk to."""

    def __init__(self, path):
        self.path = path
        self.server = MiniServer()

    def __truediv__(self, name):
        return self.path / name

    def __str__(self):
        return str(self.path)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A git repository with a.py and test_a.py tracked; and what makes a store for it."""
    # tmp_path may lie inside a repository; git must not find that one.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    (tmp_path / "a.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "test_a.py").write_text(
        "import a\n\n\ndef test_add():\n    assert a.add(1, 2) == 3\n"
    )
    (tmp_path / "notes.txt").write_text("not Python\n")
    git(tmp_path, "init")
    git(tmp_path, "add", ".")
    (tmp_path / "untracked.py").write_text("VALUE = 1\n")
    return Project(tmp_path)


def new_store(project, **kwargs):
    process_code.get_files_shas.cache_clear()  # git is asked once per process
    return RemoteStore(
        project.server, str(project), str(project / get_data_file_path()), **kwargs
    )


def ask(store, project, **kwargs):
    return store.plan(Question(ENVIRONMENT, SourceTree(str(project)), **kwargs))


def a_run(project, tests=None):
    """Ask, hand the facts of a run over, close: as the plugin does."""
    store = new_store(project)
    plan = ask(store, project)
    facts = [{"fact": "run", "environment": ENVIRONMENT, "metadata": {}}]
    if tests:
        facts.append({"fact": "results", "tests": tests})
    store.report(facts + [{"fact": "finish", "duration": 1.0, "select": True}])
    store.close()
    return store, plan


def result(store, **deps):
    return {
        "deps": [
            {
                "filename": path.replace("__", "."),
                "fsha": store.tree.get_file(path.replace("__", ".")).fs_fsha,
                "method_checksums": checksums,
            }
            for path, checksums in deps.items()
        ],
        "failed": False,
        "duration": 0.1,
        "forced": False,
    }


def last_question(project):
    question = project.server.questions[-1]
    return codec.unpack_strings(question["paths"]), question


def test_first_question_names_the_python_files_git_tracks(project):
    store = new_store(project)

    plan = ask(store, project)

    paths, question = last_question(project)
    assert paths == ["a.py", "test_a.py"]
    assert "base" not in question and "block_paths" not in question
    assert (question["environment"], question["python"]) == ENVIRONMENT[:2]
    assert question["run"] == store.run and len(store.run) == 16
    assert plan.files == {} and plan.complete


def test_next_question_sends_what_differs_with_its_blocks(project):
    first, _ = a_run(project)
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")

    second = new_store(project)
    ask(second, project)

    paths, question = last_question(project)
    assert paths == ["a.py"]
    assert codec.raw(question["base"]) == codec.checkout_digest(first.checkout)
    assert list(codec.blocks_from(question, "block_")) == ["a.py"]
    assert second.checkout["test_a.py"] == first.checkout["test_a.py"]
    assert second.checkout["a.py"] != first.checkout["a.py"]


def test_base_is_only_a_checkout_the_server_got(project):
    project.server.answers = [OSError("no connection")] * 5
    a_run(project)
    project.server.answers = []

    ask(new_store(project), project)

    assert "base" not in last_question(project)[1]
    assert (project / (get_data_file_path() + stores.SPOOL_SUFFIX)).exists()


def test_server_that_lost_the_base_is_asked_in_full(project):
    a_run(project)
    project.server.checkouts.clear()

    plan = ask(new_store(project), project)

    questions = project.server.questions[-2:]
    assert "base" in questions[0] and "base" not in questions[1]
    assert codec.unpack_strings(questions[1]["paths"]) == ["a.py", "test_a.py"]
    assert not plan.unknown_base


def results_of_a_run(project, **tests):
    """A run of another machine that recorded these results; it knew only what git tracks."""
    first = new_store(project)
    ask(first, project)
    first.report(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {
                "fact": "results",
                "tests": {
                    f"test_a.py::{name}": result(first, **deps)
                    for name, deps in tests.items()
                },
            },
        ]
    )
    first.close()
    (project / (get_data_file_path() + stores.STATE_SUFFIX)).unlink()
    return first


def test_blocks_the_server_needs_and_files_it_misses_are_supplied(project):
    results_of_a_run(
        project,
        test_add={
            "test_a__py": [1],
            "a__py": [2],
            "untracked__py": [3],
            "notes__txt": [4],
        },
    )
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")
    asked = len(project.server.questions)

    store = new_store(project)
    plan = ask(store, project)

    # The question is not repeated: the evidence goes alone.
    (question,) = project.server.questions[asked:]
    ((challenge, evidence),) = project.server.supplied
    assert codec.unpack_strings(question["paths"]) == ["a.py", "test_a.py"]
    assert challenge in project.server.kept
    assert codec.unpack_strings(evidence["paths"]) == ["notes.txt", "untracked.py"]
    assert sorted(codec.blocks_from(evidence, "block_")) == [
        "a.py",
        "notes.txt",
        "untracked.py",
    ]
    assert plan.complete and plan.tests == {}
    assert plan.files == {"test_a.py": RUN_ALL}  # the block of a.py is gone
    assert sorted(store.checkout) == ["a.py", "notes.txt", "test_a.py", "untracked.py"]


def test_question_that_the_server_did_not_keep_is_asked_again(project):
    results_of_a_run(project, test_add={"test_a__py": [1], "a__py": [2]})
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")
    asked = len(project.server.questions)
    project.server.kept = {}  # and it stays empty: another process answers `supply`
    project.server.plan = lambda question: (
        project.server.questions.append(question) or project.server._plan(question)
    )

    plan = ask(new_store(project), project)

    first, again = project.server.questions[asked:]
    assert "block_paths" not in first
    assert sorted(codec.blocks_from(again, "block_")) == ["a.py"]
    assert plan.complete and plan.files == {"test_a.py": RUN_ALL}


def test_first_plan_is_used_if_the_better_one_does_not_come(project):
    results_of_a_run(
        project,
        test_add={"test_a__py": [1], "a__py": [2]},
        test_other={"test_a__py": [1]},
    )
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")

    def no_answer(challenge, evidence):
        raise OSError("timed out")

    project.server.supply = no_answer
    plan = ask(new_store(project), project)

    # Safe as it is: the test the server could not judge runs.
    assert plan.tests == {"test_a.py::test_add": (NOT_JUDGED, pytest.approx(0.1))}
    assert plan.files == {"test_a.py": COLLECT}
    # Nobody has listed the tests of test_a.py: the stable one comes by name.
    assert plan.deselect == {"test_a.py::test_other": pytest.approx(0.1)}
    assert plan.expected == {}


def test_state_names_the_files_git_does_not_track_and_spares_reading_them(
    project, monkeypatch
):
    store = new_store(project)
    ask(store, project)
    store.report(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {
                "fact": "results",
                "tests": {
                    "test_a.py::test_add": result(
                        store, test_a__py=[1], untracked__py=[3]
                    )
                },
            },
        ]
    )
    store.close()
    state = project / (get_data_file_path() + stores.STATE_SUFFIX)
    assert json.loads(state.read_text())["more"] == ["untracked.py"]

    # The next run looks at the file; the one after has its fsha by size and time.
    a_run(project)
    assert list(json.loads(state.read_text())["files"]) == ["untracked.py"]
    monkeypatch.setattr(
        stores, "RACY_NS", -(10**12)
    )  # the state is seconds old, not days
    reads, get_source_sha = [], testmon_core.get_source_sha
    monkeypatch.setattr(
        testmon_core,
        "get_source_sha",
        lambda **kwargs: reads.append(kwargs) or get_source_sha(**kwargs),
    )
    store = new_store(project)
    fshas, _ = stores.read_checkout(SourceTree(str(project)), store.state)

    assert sorted(fshas) == ["a.py", "test_a.py", "untracked.py"]
    assert sorted(read["filename"] for read in reads) == [
        "a.py",
        "test_a.py",
    ]  # git has those

    (project / "untracked.py").write_text("VALUE = 22\n")
    monkeypatch.undo()
    changed, _ = stores.read_checkout(SourceTree(str(project)), store.state)
    assert changed["untracked.py"] != fshas["untracked.py"]


def test_facts_of_a_run(project):
    store = new_store(project)
    ask(store, project)

    store.report(
        [{"fact": "run", "environment": ENVIRONMENT, "metadata": {"ci": "true"}}]
    )
    store.report(
        [{"fact": "collected", "files": {"test_a.py": (["test_a.py::test_add"], True)}}]
    )
    store.report(
        [
            {
                "fact": "results",
                "tests": {
                    "test_a.py::test_add": result(store, test_a__py=[1]),
                    "test_a.py::test_[\n]": result(store, test_a__py=[1]),
                },
            },
            {
                "fact": "set",
                "name": "last_survey_notification_date",
                "value": "2026-12-02",
            },
            {"fact": "finish", "duration": 2.5, "select": True, "tests_all": 1},
        ]
    )
    store.close()

    server = project.server
    assert server.batches == [
        (store.run, 1, ["run"]),
        (store.run, 2, ["collected"]),
        (store.run, 3, ["results", "set", "finish"]),
    ]
    run_fact, finish = server.facts[0], server.facts[-1]
    assert (run_fact["environment"], run_fact["packages"], run_fact["ci"]) == (
        "default",
        "pytest 8.3",
        "true",
    )
    assert codec.checkout_from(run_fact) == store.checkout
    assert (finish["duration"], finish["tests_all"]) == (2.5, 1)
    assert finish["plan_ms"] >= 0
    assert list(server.results) == [
        "test_a.py::test_add"
    ]  # a name with a newline is not sent
    assert server.settings == {"last_survey_notification_date": "2026-12-02"}


def test_blocks_the_server_wants_go_with_the_facts(project):
    first = new_store(project)
    ask(first, project)
    first.report(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {
                "fact": "results",
                "tests": {
                    "test_a.py::test_add": result(first, test_a__py=[1], a__py=[2])
                },
            },
        ]
    )
    first.close()
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")
    (project / (get_data_file_path() + stores.STATE_SUFFIX)).unlink()

    store = new_store(project)
    ask(store, project)
    store.report(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {"fact": "finish", "duration": 1.0},
        ]
    )
    store.close()

    assert project.server.kinds()[-3:] == ["run", "blocks", "finish"]
    assert ("a.py", store.checkout["a.py"]) in project.server.blocks


@pytest.mark.parametrize(
    "error",
    [
        Fault(1, "<class 'Exception'>:method \"plan\" is not supported"),
        AttributeError("plan"),
    ],
    ids=["a server of the calls", "a database object"],
)
def test_server_without_protocol_2(project, error):
    project.server.plan_error = error

    with pytest.raises(NotSupported):
        ask(new_store(project, url="http://testmon.invalid/"), project)

    # It is not asked again for a day.
    asked = len(project.server.questions)
    with pytest.raises(NotSupported):
        ask(new_store(project, url="http://testmon.invalid/"), project)
    assert len(project.server.questions) == asked + isinstance(error, AttributeError)
    ask_another = new_store(project, url="http://other.invalid/")
    project.server.plan_error = None
    assert ask(ask_another, project).complete


def test_other_faults_are_failures(project):
    project.server.plan_error = Fault(1, "<class 'sqlite3.OperationalError'>:locked")

    with pytest.raises(stores.REMOTE_ERRORS):
        ask(new_store(project), project)


#
# The sender
#
@pytest.fixture
def http_server():
    """A MiniServer behind HTTP; `server.proxy(path)` connects to it."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # pylint: disable=invalid-name
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers["Content-Encoding"] == "gzip":
                body = gzip.decompress(body)
            params, method = loads(body, use_builtin_types=True)
            httpd.requests.append((self.path, method, self.headers["Content-Encoding"]))
            try:
                response = dumps(
                    (getattr(httpd.mini, method)(*params),),
                    methodresponse=True,
                    allow_none=True,
                )
            except OSError:
                self.send_error(502)
                return
            except Fault as fault:
                response = dumps(fault, allow_none=True)
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(response.encode())))
            self.end_headers()
            self.wfile.write(response.encode())

        def log_message(self, format, *args):  # pylint: disable=redefined-builtin
            pass

    # A thread per connection: the question and the sender keep theirs open.
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.daemon_threads = True
        httpd.mini = MiniServer()
        httpd.requests = []
        url = f"http://127.0.0.1:{httpd.server_port}/"

        def proxy(path, timeout=None):
            return ServerProxy(
                url + path,
                allow_none=True,
                transport=testmon_core.timeout_transport(
                    url,
                    headers=[("x-api-key", "k")],
                    timeout=timeout,
                    gzip_requests=True,
                ),
            )

        httpd.proxy = proxy
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()


def fact(name, size=10):
    return {"fact": "set", "name": name, "value": "v" * size}


def test_sender_hands_facts_over_in_order_beside_the_caller(http_server, tmp_path):
    sender = Sender("run1", lambda: http_server.proxy("w"), str(tmp_path / "spool"))

    sender.put(fact("a"))
    sender.put(fact("b"))
    time.sleep(0.2)  # not sent yet: a batch waits a second for more
    assert http_server.mini.batches == []
    sender.put(fact("big", stores.BATCH_BYTES))  # enough for a batch
    sender.put(fact("c"))
    sender.flush(5)

    assert [fact["name"] for fact in http_server.mini.facts] == ["a", "b", "big", "c"]
    assert [batch[:2] for batch in http_server.mini.batches] == [
        ("run1", 1),
        ("run1", 2),
    ]
    assert sender.sent == {("run1", 1), ("run1", 2)}
    assert {request[0] for request in http_server.requests} == {"/w"}
    assert http_server.requests[0][2] == "gzip"  # the big batch
    assert not (tmp_path / "spool").exists()


def test_sender_sends_a_batch_after_a_second(http_server, tmp_path, monkeypatch):
    monkeypatch.setattr(stores, "BATCH_SECONDS", 0.1)
    sender = Sender("run1", lambda: http_server.proxy("w"), str(tmp_path / "spool"))

    sender.put(fact("a"))
    deadline = time.time() + 5
    while not http_server.mini.batches and time.time() < deadline:
        time.sleep(0.01)

    assert http_server.mini.batches == [("run1", 1, ["set"])]
    sender.flush(5)


def test_batch_without_an_answer_is_repeated_with_its_seq(
    http_server, tmp_path, monkeypatch
):
    monkeypatch.setattr(stores, "FIRST_PAUSE", 0.01)
    http_server.mini.answers = [OSError("down"), codec.LATER, OSError("down")]
    sender = Sender("run1", lambda: http_server.proxy("w"), str(tmp_path / "spool"))

    sender.put(fact("a"))
    sender.flush(5)
    sender.flush(5)  # nothing more to do

    assert http_server.mini.batches == [("run1", 1, ["set"])]
    assert len(http_server.requests) == 4


def test_batch_the_server_cannot_take_does_not_hold_the_others(
    http_server, tmp_path, monkeypatch
):
    monkeypatch.setattr(stores, "FIRST_PAUSE", 0.01)
    http_server.mini.answers = [Fault(1, "a bug")] * stores.REFUSALS
    sender = Sender("run1", lambda: http_server.proxy("w"), str(tmp_path / "spool"))

    sender.put(fact("big", stores.BATCH_BYTES))
    sender.put(fact("b"))
    sender.put({"fact": "set", "name": "more than XML-RPC carries", "value": 2**40})
    sender.put(fact("big", stores.BATCH_BYTES))
    sender.put(fact("c"))
    sender.flush(5)

    assert [fact["name"] for fact in http_server.mini.facts] == ["c"]
    assert http_server.mini.batches == [("run1", 3, ["set"])]
    assert not (tmp_path / "spool").exists()


def test_stop_drops_everything(http_server, tmp_path):
    http_server.mini.answers = [codec.STOP]
    sender = Sender("run1", lambda: http_server.proxy("w"), str(tmp_path / "spool"))

    sender.put(fact("a"))
    sender.flush(5)
    sender.put(fact("b"))
    sender.flush(5)

    assert sender.stopped and http_server.mini.batches == []
    assert len(http_server.requests) == 1
    assert not (tmp_path / "spool").exists()


def test_what_is_not_handed_over_in_time_waits_for_the_next_run(
    http_server, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(stores, "FIRST_PAUSE", 0.01)
    http_server.mini.answers = [OSError("down")] * 1000
    spool = tmp_path / "spool"
    sender = Sender("run1", lambda: http_server.proxy("w"), str(spool))
    sender.put(fact("a"))
    sender.put(fact("big", stores.BATCH_BYTES))
    sender.put(fact("b"))

    started = time.monotonic()
    sender.flush(0.3)

    assert 0.25 < time.monotonic() - started < 2
    assert spool.exists() and "wait in" in caplog.text
    assert http_server.mini.batches == []

    http_server.mini.answers = []
    later = Sender("run2", lambda: http_server.proxy("w"), str(spool))
    later.put(fact("c"))
    later.flush(5)

    assert [batch[:2] for batch in http_server.mini.batches] == [
        ("run1", 1),
        ("run1", 2),
        ("run2", 1),
    ]
    assert [fact["name"] for fact in http_server.mini.facts] == ["a", "big", "b", "c"]
    assert not spool.exists()


def test_sender_of_a_forked_process_does_nothing(tmp_path):
    server = MiniServer()
    sender = Sender("run1", lambda: server, str(tmp_path / "spool"), threaded=False)
    sender._pid += 1  # as if this were the child  # pylint: disable=protected-access

    sender.put(fact("a"))
    sender.sent_inline()
    sender.flush(1)

    assert server.batches == [] and not (tmp_path / "spool").exists()


def test_question_and_facts_use_their_own_connections(http_server, project):
    store = RemoteStore(
        http_server.proxy(""),  # for the calls of a server without protocol 2: not used
        str(project),
        str(project / get_data_file_path()),
        connect=http_server.proxy,
        url="http://testmon.invalid/",
    )
    process_code.get_files_shas.cache_clear()

    plan = ask(store, project)
    store.report([{"fact": "run", "environment": ENVIRONMENT, "metadata": {}}])
    store.close()

    assert plan.complete
    assert [request[:2] for request in http_server.requests] == [
        ("/q", "plan"),
        ("/w", "report"),
    ]
    state = State(str(project / get_data_file_path()) + stores.STATE_SUFFIX)
    assert state.get("base", False) and sorted(state.get("checkout", {})) == [
        "a.py",
        "test_a.py",
    ]


#
# The plugin with a server of protocol 2
#
@pytest.fixture(params=RUNS)
def tmnet_run(pytester, request):
    """tmnet_run(*args) -> RunResult of `pytest *args` with `tmnet_run.server` as testmon.net."""
    pytester.makepyfile(
        lib="def value():\n    return 1\n",
        test_lib="import lib\n\ndef test_lib():\n    assert lib.value()\n",
        test_other="def test_other():\n    pass\n\ndef test_more():\n    pass\n",
    )
    server = MiniServer()

    def run_with(*args):
        class Plugin:
            @pytest.hookimpl(tryfirst=True)
            def pytest_configure(self, config):
                config.tmnet = server

        return pytester.runpytest_inprocess(*args, *request.param, plugins=[Plugin()])

    run_with.server = server
    # An xdist controller does not say how many tests its workers deselected.
    run_with.deselected = lambda count: 0 if request.param else count
    return run_with


def test_one_question_and_a_stream_of_facts(tmnet_run, pytester):
    tmnet_run("--testmon").assert_outcomes(passed=3)
    server = tmnet_run.server
    assert len(server.questions) == 1
    kinds = server.kinds()  # under xdist the results come in several facts
    assert (kinds[0], kinds[-1]) == ("run", "finish")
    assert set(kinds) == {"run", "set", "collected", "results", "finish"}
    assert kinds.index("collected") < kinds.index("results")
    assert sorted(server.results) == [
        "test_lib.py::test_lib",
        "test_other.py::test_more",
        "test_other.py::test_other",
    ]

    # Nothing changed: no file is collected.
    result = tmnet_run("--testmon")
    result.assert_outcomes()
    result.stdout.fnmatch_lines(["*changed files: 0, unchanged files: 3*"])

    pytester.makepyfile(lib="def value():\n    return 2\n")
    tmnet_run("--testmon").assert_outcomes(passed=1)

    assert not (pytester.path / get_data_file_path()).exists()


def test_file_pytest_is_started_for_has_its_stable_tests_deselected(
    tmnet_run, pytester
):
    tmnet_run("--testmon").assert_outcomes(passed=3)

    # pytest collects the file it is started for. The plan names nothing to run there,
    # and says what it expects the file to have.
    result = tmnet_run("--testmon", "test_other.py")

    result.assert_outcomes(deselected=tmnet_run.deselected(2))
    assert codec.unpack_strings(tmnet_run.server.questions[-1]["collect"]) == [
        "test_other.py"
    ]


def test_file_with_other_tests_than_the_plan_expects_runs(tmnet_run, pytester):
    tmnet_run("--testmon").assert_outcomes(passed=3)
    # The server takes test_other.py to have one test, and a client finds two: what the
    # file collects depends on more than the file.
    server = tmnet_run.server
    del server.results["test_other.py::test_more"]
    for names in server.lists.values():
        names.discard("test_other.py::test_more")

    tmnet_run("--testmon", "test_other.py").assert_outcomes(passed=2)

    # The client said what it found: now the plan knows the file.
    tmnet_run("--testmon", "test_other.py").assert_outcomes(
        deselected=tmnet_run.deselected(2)
    )


def test_new_version_of_a_test_file_is_collected_once(tmnet_run, pytester):
    tmnet_run("--testmon").assert_outcomes(passed=3)
    # No block of test_other.py changes, so nothing has to run. But nobody has said yet
    # which tests this version has.
    pytester.makepyfile(
        test_other="def test_other():\n    pass\n\ndef test_more():\n    pass\n# a comment\n"
    )

    first = tmnet_run("--testmon")
    again = tmnet_run("--testmon")

    first.assert_outcomes(deselected=tmnet_run.deselected(2))
    again.assert_outcomes()  # not collected any more
    assert len(tmnet_run.server.lists) == 3


def test_new_test_in_a_file_nobody_listed_runs_alone(tmnet_run, pytester, monkeypatch):
    cases = (
        "import os\nimport pytest\n\n"
        "@pytest.mark.parametrize('case', os.environ.get('CASES', 'a').split(','))\n"
        "def test_case(case):\n    pass\n"
    )
    pytester.makepyfile(test_cases=cases)
    tmnet_run("--testmon").assert_outcomes(passed=4)
    # Another version of the file (a comment: no block changes) and a case more.
    pytester.makepyfile(test_cases=cases + "# a comment\n")
    monkeypatch.setenv("CASES", "a,b")

    # Nobody has said which tests this version has: the plan names the stable one,
    # and what pytest finds besides is new.
    tmnet_run("--testmon").assert_outcomes(passed=1, deselected=tmnet_run.deselected(1))
    tmnet_run("--testmon").assert_outcomes()  # now the list is there


def test_tests_of_a_unittest_class_are_on_the_list_of_their_file(tmnet_run, pytester):
    pytester.makepyfile(
        test_case="import unittest\n\nclass TestCase(unittest.TestCase):\n"
        "    def test_one(self):\n        pass\n"
    )

    tmnet_run("--testmon").assert_outcomes(passed=4)

    assert {"test_case.py::TestCase::test_one"} in tmnet_run.server.lists.values()
    tmnet_run("--testmon").assert_outcomes()  # no file is collected


def test_test_that_failed_runs_again(tmnet_run, pytester):
    pytester.makepyfile(test_failing="def test_failing():\n    assert False\n")
    tmnet_run("--testmon").assert_outcomes(passed=3, failed=1)

    tmnet_run("--testmon").assert_outcomes(failed=1)


def test_no_plan_means_testmondata_and_the_facts_are_still_sent(
    tmnet_run, pytester, caplog
):
    server = tmnet_run.server
    server.plan_error = OSError("timed out")

    tmnet_run("--testmon").assert_outcomes(passed=3)

    assert "falling back to .testmondata" in caplog.text
    assert (pytester.path / get_data_file_path()).exists()
    assert "results" in server.kinds() and len(server.results) == 3

    # The local data selects while the server gives no plan ...
    pytester.makepyfile(lib="def value():\n    return 2\n")
    tmnet_run("--testmon").assert_outcomes(passed=1)
    # ... and the server has what those runs found out.
    server.plan_error = None
    tmnet_run("--testmon").assert_outcomes()


def test_answer_that_is_no_plan_means_testmondata(tmnet_run, pytester, caplog):
    tmnet_run.server.plan = lambda question: {"file_status": codec.pack(b"\x01" * 99)}

    tmnet_run("--testmon").assert_outcomes(passed=3)

    assert "falling back to .testmondata" in caplog.text
    assert (pytester.path / get_data_file_path()).exists()


def test_mirror_gets_the_same_facts(tmnet_run, pytester):
    tmnet_run("--testmon", "--tmnet-mirror").assert_outcomes(passed=3)
    pytester.makepyfile(lib="def value():\n    return 2\n")
    tmnet_run("--testmon", "--tmnet-mirror").assert_outcomes(passed=1)

    # the local database alone selects what changed since: only test_lib depends on lib
    pytester.makepyfile(lib="def value():\n    return 3\n")
    pytester.runpytest_inprocess("--testmon").assert_outcomes(passed=1)


def test_survey_notice_is_a_setting_of_the_project(tmnet_run):
    notice = "*https://testmon.org/survey*"

    tmnet_run("--testmon").stdout.fnmatch_lines([notice])
    tmnet_run("--testmon").stdout.no_fnmatch_line(notice)

    assert list(tmnet_run.server.settings) == ["last_survey_notification_date"]


def test_savings_come_with_the_plan(tmnet_run, pytester):
    tmnet_run("--testmon").assert_outcomes(passed=3)
    pytester.makepyfile(lib="def value():\n    return 2\n")

    result = tmnet_run("--testmon", "-vv")

    result.stdout.fnmatch_lines(["*this run: 2/3 (67%) tests*"])
    finish = tmnet_run.server.facts[-1]
    assert (finish["tests_saved"], finish["tests_all"]) == (2, 3)


class CountingCalls:
    """A database of the calls (no plan): counts them."""

    def __init__(self, datafile):
        self.database = testmon_core.db.DB(datafile)
        self.calls = []

    def __getattr__(self, name):
        if name == "plan":
            raise AttributeError(name)
        self.calls.append(name)
        return getattr(self.database, name)

    def close(self):
        self.database.close()


def test_calls_of_a_run_against_a_server_without_protocol_2(pytester):
    pytester.makepyfile(test_a="def test_a():\n    pass\n")
    remotes = []

    class Plugin:
        @pytest.hookimpl(tryfirst=True)
        def pytest_configure(self, config):
            remotes.append(CountingCalls(str(pytester.path / "remote.db")))
            config.tmnet = remotes[-1]

    pytester.runpytest_inprocess(
        "--testmon", "-vv", plugins=[Plugin()]
    ).assert_outcomes(passed=1)

    assert remotes[0].calls == [
        "initiate_execution",
        "fetch_unknown_files",
        "determine_tests",
        "filenames",
        "all_test_executions",
        "fetch_attribute",
        "write_attribute",
        "all_test_executions",  # after collection: which tests are new, which are gone
        "insert_test_file_fps",
        "delete_test_executions",
        "insert_test_file_fps",
        "finish_execution",
        "fetch_saving_stats",
    ]
