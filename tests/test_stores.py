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
    ALL_STABLE,
    ALL_TO_RUN,
    NOT_JUDGED,
    SOME_TO_RUN,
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
    """A store that speaks protocol 2: one result per test, judged by the versions of the
    files it depends on, or by their blocks where it has them."""

    def __init__(self):
        self.results = {}  # test name: (deps as [(path, key, checksums)], failed, duration)
        self.blocks = {}  # (path, key): the block checksums of that version
        self.checkouts = {}  # digest: checkout
        self.settings = {}
        self.questions = []
        self.batches = []  # (run, seq, [the facts' kinds])
        self.facts = []
        self.answers = []  # what the next calls of push answer, or raise
        self.select_error = None

    def select(self, question):
        self.questions.append(question)
        if self.select_error:
            raise self.select_error
        checkout = codec.checkout_from(question, self.checkouts.get)
        if checkout is None:
            return {"unknown_base": True}
        paths = sorted(checkout)
        blocks = {
            (path, checkout[path]): set(checksums)
            for path, checksums in codec.blocks_from(question, "block_").items()
        }
        statuses = bytearray(len(paths))
        for path in blocks:
            statuses[paths.index(path[0])] |= codec.BLOCKS_WANTED
        missing, by_file = set(), {}
        for name, (deps, failed, duration) in self.results.items():
            state = codec.FAILED if failed else STABLE
            for path, key, checksums in deps:
                version = (path, checkout.get(path))
                if path not in checkout:
                    missing.add(path)
                    state = AFFECTED
                elif checkout[path] != key and version in {**self.blocks, **blocks}:
                    if not set(checksums) <= {**self.blocks, **blocks}[version]:
                        state = AFFECTED
                elif checkout[path] != key:
                    statuses[paths.index(path)] |= (
                        codec.BLOCKS_WANTED | codec.BLOCKS_NEEDED
                    )
                    state = max(state, NOT_JUDGED) if state != AFFECTED else state
            if codec.file_of(name) in checkout:
                by_file.setdefault(codec.file_of(name), []).append(
                    (name, state, duration)
                )
        listed = {}
        always = set(codec.unpack_strings(question.get("list", b"")))
        for path, tests in by_file.items():
            states = {state for _, state, _ in tests}
            status = (
                ALL_STABLE
                if states == {STABLE}
                else SOME_TO_RUN
                if STABLE in states
                else ALL_TO_RUN
            )
            statuses[paths.index(path)] |= status
            if status == SOME_TO_RUN or path in always:
                listed[paths.index(path)] = sorted(tests)
        return codec.verdict_columns(
            statuses,
            listed,
            paths=paths,
            missing=codec.pack_strings(sorted(missing)),
            known_tests=sum(map(len, by_file.values())),
            stable_tests=sum(
                state == STABLE for tests in by_file.values() for _, state, _ in tests
            ),
            known_files=len(
                {path for deps, _, _ in self.results.values() for path, _, _ in deps}
            ),
            settings=self.settings,
        )

    def push(self, run, seq, facts):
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
                for path, (names, complete) in codec.collected_from(fact).items():
                    for name in names:
                        self.results.setdefault(
                            name, ([(path, b"never", [])], False, 0.0)
                        )
                    for name in [n for n in self.results if codec.file_of(n) == path]:
                        if complete and name not in names:
                            del self.results[name]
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
    return store.select(Question(ENVIRONMENT, SourceTree(str(project)), **kwargs))


def a_run(project, tests=None):
    """Ask, hand the facts of a run over, close: as the plugin does."""
    store = new_store(project)
    verdict = ask(store, project)
    facts = [{"fact": "run", "environment": ENVIRONMENT, "metadata": {}}]
    if tests:
        facts.append({"fact": "results", "tests": tests})
    store.push(facts + [{"fact": "finish", "duration": 1.0, "select": True}])
    store.close()
    return store, verdict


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

    verdict = ask(store, project)

    paths, question = last_question(project)
    assert paths == ["a.py", "test_a.py"]
    assert "base" not in question and "block_paths" not in question
    assert (question["environment"], question["python"]) == ENVIRONMENT[:2]
    assert verdict.files == {} and verdict.complete
    assert len(store.run) == 16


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

    verdict = ask(new_store(project), project)

    questions = project.server.questions[-2:]
    assert "base" in questions[0] and "base" not in questions[1]
    assert codec.unpack_strings(questions[1]["paths"]) == ["a.py", "test_a.py"]
    assert not verdict.unknown_base


def test_blocks_the_server_needs_and_files_it_misses_make_a_second_question(project):
    first = new_store(project)
    ask(first, project)
    first.push(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {
                "fact": "results",
                "tests": {
                    "test_a.py::test_add": result(
                        first,
                        test_a__py=[1],
                        a__py=[2],
                        untracked__py=[3],
                        notes__txt=[4],
                    )
                },
            },
        ]
    )
    first.close()
    (project / get_data_file_path()).with_name(
        get_data_file_path() + stores.STATE_SUFFIX
    ).unlink()  # another machine: it knows only what git tracks
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")
    asked = len(project.server.questions)

    store = new_store(project)
    verdict = ask(store, project)

    first_question, second_question = project.server.questions[asked:]
    assert codec.unpack_strings(first_question["paths"]) == ["a.py", "test_a.py"]
    assert codec.unpack_strings(second_question["paths"]) == [
        "a.py",
        "notes.txt",
        "test_a.py",
        "untracked.py",
    ]
    assert sorted(codec.blocks_from(second_question, "block_")) == [
        "a.py",
        "notes.txt",
        "untracked.py",
    ]
    assert verdict.complete and verdict.tests == {}
    assert verdict.files == {"test_a.py": ALL_TO_RUN}  # the block of a.py is gone


def test_first_verdict_is_used_if_the_second_does_not_come(project):
    first, _ = a_run(project)
    first = new_store(project)
    ask(first, project)
    first.push(
        [
            {"fact": "run", "environment": ENVIRONMENT, "metadata": {}},
            {
                "fact": "results",
                "tests": {
                    "test_a.py::test_add": result(first, test_a__py=[1], a__py=[2]),
                    "test_a.py::test_other": result(first, test_a__py=[1]),
                },
            },
        ]
    )
    first.close()
    (project / "a.py").write_text("def add(a, b):\n    return b + a\n")
    (project / (get_data_file_path() + stores.STATE_SUFFIX)).unlink()

    class OnlyOnce(MiniServer):
        def select(self, question):
            if self.questions:
                raise OSError("timed out")
            return super().select(question)

    project.server.__class__ = OnlyOnce
    project.server.questions.clear()
    verdict = ask(new_store(project), project)

    assert verdict.tests == {
        "test_a.py::test_add": (NOT_JUDGED, pytest.approx(0.1)),
        "test_a.py::test_other": (STABLE, pytest.approx(0.1)),
    }


def test_state_names_the_files_git_does_not_track_and_spares_reading_them(
    project, monkeypatch
):
    store = new_store(project)
    ask(store, project)
    store.push(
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

    store.push(
        [{"fact": "run", "environment": ENVIRONMENT, "metadata": {"ci": "true"}}]
    )
    store.push(
        [{"fact": "collected", "files": {"test_a.py": (["test_a.py::test_add"], True)}}]
    )
    store.push(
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
    assert finish["select_ms"] >= 0
    assert list(server.results) == [
        "test_a.py::test_add"
    ]  # a name with a newline is not sent
    assert server.settings == {"last_survey_notification_date": "2026-12-02"}


def test_blocks_the_server_wants_go_with_the_facts(project):
    first = new_store(project)
    ask(first, project)
    first.push(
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
    store.push(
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
        Fault(1, "<class 'Exception'>:method \"select\" is not supported"),
        AttributeError("select"),
    ],
    ids=["a server of the calls", "a database object"],
)
def test_server_without_protocol_2(project, error):
    project.server.select_error = error

    with pytest.raises(NotSupported):
        ask(new_store(project, url="http://testmon.invalid/"), project)

    # It is not asked again for a day.
    asked = len(project.server.questions)
    with pytest.raises(NotSupported):
        ask(new_store(project, url="http://testmon.invalid/"), project)
    assert len(project.server.questions) == asked + isinstance(error, AttributeError)
    ask_another = new_store(project, url="http://other.invalid/")
    project.server.select_error = None
    assert ask(ask_another, project).complete


def test_other_faults_are_failures(project):
    project.server.select_error = Fault(1, "<class 'sqlite3.OperationalError'>:locked")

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

    verdict = ask(store, project)
    store.push([{"fact": "run", "environment": ENVIRONMENT, "metadata": {}}])
    store.close()

    assert verdict.complete
    assert [request[:2] for request in http_server.requests] == [
        ("/q", "select"),
        ("/w", "push"),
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
    pytester.makepyfile(
        test_other="def test_other():\n    pass\n\ndef test_more():\n    pass\n\n"
        "def test_new():\n    pass\n"
    )
    tmnet_run("--testmon").assert_outcomes(passed=3)  # the file changed: all its tests

    # pytest collects the file it is started for; of its tests only the new one is not stable.
    pytester.makepyfile(
        test_other="def test_other():\n    pass\n\ndef test_more():\n    pass\n\n"
        "def test_new():\n    pass\n\n# a comment changes no block\n"
    )
    del tmnet_run.server.results["test_other.py::test_new"]
    result = tmnet_run("--testmon", "test_other.py")

    result.assert_outcomes(passed=1)
    assert codec.unpack_strings(tmnet_run.server.questions[-1]["list"]) == [
        "test_other.py"
    ]


def test_test_that_failed_runs_again(tmnet_run, pytester):
    pytester.makepyfile(test_failing="def test_failing():\n    assert False\n")
    tmnet_run("--testmon").assert_outcomes(passed=3, failed=1)

    tmnet_run("--testmon").assert_outcomes(failed=1)


def test_no_verdict_means_testmondata_and_the_facts_are_still_sent(
    tmnet_run, pytester, caplog
):
    server = tmnet_run.server
    server.select_error = OSError("timed out")

    tmnet_run("--testmon").assert_outcomes(passed=3)

    assert "falling back to .testmondata" in caplog.text
    assert (pytester.path / get_data_file_path()).exists()
    assert "results" in server.kinds() and len(server.results) == 3

    # The local data selects while the server gives no verdict ...
    pytester.makepyfile(lib="def value():\n    return 2\n")
    tmnet_run("--testmon").assert_outcomes(passed=1)
    # ... and the server has what those runs found out.
    server.select_error = None
    tmnet_run("--testmon").assert_outcomes()


def test_answer_that_is_no_verdict_means_testmondata(tmnet_run, pytester, caplog):
    tmnet_run.server.select = lambda question: {"file_status": codec.pack(b"\x01" * 99)}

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


def test_savings_come_with_the_verdict(tmnet_run, pytester):
    tmnet_run("--testmon").assert_outcomes(passed=3)
    pytester.makepyfile(lib="def value():\n    return 2\n")

    result = tmnet_run("--testmon", "-vv")

    result.stdout.fnmatch_lines(["*this run: 2/3 (67%) tests*"])
    finish = tmnet_run.server.facts[-1]
    assert (finish["tests_saved"], finish["tests_all"]) == (2, 3)


class CountingCalls:
    """A database of the calls (no select): counts them."""

    def __init__(self, datafile):
        self.database = testmon_core.db.DB(datafile)
        self.calls = []

    def __getattr__(self, name):
        if name == "select":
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
