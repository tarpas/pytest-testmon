"""The messages of protocol 2: what goes into columns comes out of them, also through XML-RPC."""

import math
import xmlrpc.client

import pytest

from testmon import codec

SHA_A = "0123456789abcdef0123456789abcdef01234567"
SHA_B = "fedcba9876543210fedcba9876543210fedcba98"


def over_xmlrpc(message):
    """As the other side gets it; with use_builtin_types or with xmlrpc.client.Binary."""
    body = xmlrpc.client.dumps((message,), "plan", allow_none=True)
    return xmlrpc.client.loads(body)[0][0]


def test_numbers_are_little_endian_arrays():
    packed = codec.pack_ints("I", [1, 258])

    assert codec.unpack(packed) == b"\x01\x00\x00\x00\x02\x01\x00\x00"
    assert list(codec.unpack_ints("I", packed)) == [1, 258]
    assert list(codec.unpack_ints("i", codec.pack_ints("i", [-1, 2**31 - 1]))) == [
        -1,
        2**31 - 1,
    ]


def test_strings_are_joined_by_newlines():
    names = ["test_a.py::test_1", "tests/ž.py::test_[\x01-\t]", ""]

    packed = codec.pack_strings(names)

    assert codec.unpack_strings(packed) == names
    assert codec.unpack_strings(b"") == []
    assert codec.unpack_strings(codec.pack_strings([""]), count=1) == [""]
    assert codec.unpack_strings(b"", count=0) == []
    with pytest.raises(ValueError):
        codec.pack_strings(["a\nb"])
    with pytest.raises(ValueError):
        codec.unpack_strings(codec.pack(b"a\nb"), count=3)


def test_column_is_compressed_and_bounded(monkeypatch):
    names = [f"tests/test_module_{i}.py::TestClass::test_method" for i in range(1000)]

    packed = codec.pack_strings(names)

    assert len(packed) < len("\n".join(names)) / 5
    assert codec.unpack(b"") == b"" == codec.unpack(codec.pack(b""))
    monkeypatch.setattr(codec, "MAX_COLUMN_BYTES", 1000)
    with pytest.raises(ValueError):
        codec.unpack(packed)  # more than a column may hold
    with pytest.raises(ValueError):
        codec.unpack(codec.pack(b"a" * 100)[:-4])  # cut short


def test_control_characters_survive_xmlrpc():
    # As a string, the control character would not be valid XML.
    names = ["test_a.py::test_[\x01]", "test_a.py::test_[\x1f]"]

    received = over_xmlrpc({"names": codec.pack_strings(names)})

    assert codec.unpack_strings(received["names"]) == names


def test_version_key_is_the_start_of_the_hash():
    assert codec.version_key(SHA_A) == bytes.fromhex(SHA_A[:16])
    assert codec.version_key(SHA_A[:16]) == codec.version_key(SHA_A)
    assert codec.version_text(codec.version_key(SHA_A)) == SHA_A[:16]
    # Whatever else a storage calls a version gets a key too, always the same one.
    assert (
        codec.version_key("100") == codec.version_key("100") != codec.version_key("101")
    )
    assert len(codec.version_key("100")) == codec.HASH_BYTES
    assert codec.version_text(codec.version_key(None)) is None


def checkout(**files):
    return {f"{name}.py": codec.version_key(sha) for name, sha in files.items()}


def test_checkout_in_full():
    files = checkout(b=SHA_B, a=SHA_A)

    columns = over_xmlrpc(codec.checkout_columns(files))

    assert codec.unpack_strings(columns["paths"]) == ["a.py", "b.py"]
    assert codec.checkout_from(columns) == files


def test_checkout_as_a_difference():
    base = checkout(a=SHA_A, b=SHA_A, gone=SHA_A)
    files = checkout(a=SHA_A, b=SHA_B, new=SHA_B)

    columns = over_xmlrpc(codec.checkout_columns(files, base))

    assert codec.unpack_strings(columns["paths"]) == ["b.py", "new.py"]
    assert codec.unpack_strings(columns["removed"]) == ["gone.py"]
    assert codec.raw(columns["base"]) == codec.checkout_digest(base)
    assert (
        codec.checkout_from(columns, {codec.checkout_digest(base): base}.get) == files
    )
    assert codec.checkout_from(columns, lambda digest: None) is None
    assert base == checkout(a=SHA_A, b=SHA_A, gone=SHA_A)  # not changed


def test_checkout_digest_names_the_content():
    assert codec.checkout_digest(checkout(a=SHA_A, b=SHA_B)) == codec.checkout_digest(
        checkout(b=SHA_B, a=SHA_A)
    )
    assert codec.checkout_digest(checkout(a=SHA_A)) != codec.checkout_digest(
        checkout(a=SHA_B)
    )
    assert codec.checkout_digest(checkout(a=SHA_A)) != codec.checkout_digest(
        checkout(b=SHA_A)
    )


def test_question():
    files = checkout(a=SHA_A, test_a=SHA_B)
    question = over_xmlrpc(
        codec.question_columns(
            ("default", "3.13.1", "pytest 8.3"),
            files,
            blocks={"a.py": [1, -2, 3], "test_a.py": None},
            budget=7.5,
            client="3.0.0",
            collect={"test_a.py"},
            run="0123456789abcdef",
        )
    )

    assert (question["environment"], question["python"]) == ("default", "3.13.1")
    assert codec.raw(question["packages"]) == codec.packages_digest("pytest 8.3")
    assert codec.checkout_from(question) == files
    assert {
        path: list(checksums)
        for path, checksums in codec.blocks_from(question, prefix="block_").items()
    } == {"a.py": [1, -2, 3], "test_a.py": []}
    assert question["budget_ms"] == 7500
    assert codec.unpack_strings(question["collect"]) == ["test_a.py"]
    assert question["run"] == "0123456789abcdef"


def test_plan():
    files = checkout(
        a=SHA_A, test_a=SHA_A, test_b=SHA_A, test_c=SHA_A, test_d=SHA_A, test_e=SHA_A
    )
    paths = sorted(files)
    statuses = bytearray(len(paths))
    statuses[paths.index("a.py")] = codec.BLOCKS_WANTED | codec.BLOCKS_NEEDED
    statuses[paths.index("test_a.py")] = codec.COLLECT
    statuses[paths.index("test_b.py")] = codec.SKIP | codec.BLOCKS_WANTED
    statuses[paths.index("test_c.py")] = codec.RUN_ALL
    statuses[paths.index("test_d.py")] = codec.COLLECT
    statuses[paths.index("test_e.py")] = codec.COLLECT
    named = {
        paths.index("test_a.py"): [
            ("test_a.py::TestA::test_2[a-1]", codec.NOT_JUDGED, None),
            ("test_a.py::test_3", codec.FAILED, 2.0),
        ],
        # The store does not know the tests of this version of test_e.py: it names
        # the stable one as well, and expects nothing.
        paths.index("test_e.py"): [
            ("test_e.py::test_5", codec.STABLE, 1.5),
            ("test_e.py::test_6", codec.AFFECTED, 0.5),
        ],
    }
    expected = {
        paths.index("test_a.py"): codec.names_digest(
            "test_a.py", ["test_a.py::test_1"]
        ),
        # Nothing to run in test_d.py, but it is collected: what to deselect there.
        paths.index("test_d.py"): codec.names_digest(
            "test_d.py", ["test_d.py::test_4"]
        ),
    }

    plan = codec.plan_from(
        over_xmlrpc(
            codec.plan_columns(
                statuses,
                named,
                expected,
                paths=paths,
                missing=codec.pack_strings(["templates/a.html"]),
                challenge=b"\x01" * 8,
                known_tests=7,
                stable_tests=4,
                known_seconds=9.5,
                stable_seconds=3.25,
                known_files=3,
                settings={"last_survey_notification_date": "2026-12-02"},
                as_of=41,
                later_key=b"\x00",
            )
        ),
        files,
    )

    assert plan.files == {
        "test_a.py": codec.COLLECT,
        "test_b.py": codec.SKIP,
        "test_c.py": codec.RUN_ALL,
        "test_d.py": codec.COLLECT,
        "test_e.py": codec.COLLECT,
    }
    assert plan.tests == {
        "test_a.py::TestA::test_2[a-1]": (codec.NOT_JUDGED, 0.0),
        "test_a.py::test_3": (codec.FAILED, 2.0),
        "test_e.py::test_6": (codec.AFFECTED, 0.5),
    }
    assert plan.deselect == {"test_e.py::test_5": 1.5}
    assert plan.expected == {
        "test_a.py": codec.names_digest("test_a.py", ["test_a.py::test_1"]),
        "test_d.py": codec.names_digest("test_d.py", ["test_d.py::test_4"]),
    }
    assert plan.stable is None  # this store does not name them
    assert (plan.wanted, plan.needed) == ({"a.py", "test_b.py"}, {"a.py"})
    assert plan.missing == {"templates/a.html"}
    assert not plan.complete and plan.challenge == b"\x01" * 8
    assert (plan.known_tests, plan.stable_tests) == (7, 4)
    assert (plan.known_seconds, plan.stable_seconds) == (9.5, 3.25)
    assert plan.known_files == 3
    assert plan.settings == {"last_survey_notification_date": "2026-12-02"}
    assert plan.as_of == 41


def test_plan_is_about_the_checkout_of_the_question():
    files = checkout(a=SHA_A, b=SHA_A)

    with pytest.raises(ValueError):
        codec.plan_from(codec.plan_columns(bytes(1), {}, {}, paths=["a.py"]), files)
    assert codec.plan_from({"unknown_base": True}, files).unknown_base
    assert codec.plan_from({"unknown_challenge": True}, files).unknown_challenge


def test_names_digest_is_of_the_set_of_tests():
    names = ["test_a.py::test_2", "test_a.py::test_1", "test_a.py::test_[\n]"]

    digest = codec.names_digest("test_a.py", names)

    # Whatever the order, and without a name that cannot be sent.
    assert digest == codec.names_digest("test_a.py", reversed(names[:2]))
    assert digest != codec.names_digest("test_a.py", names[:1])
    assert codec.names_digest("test_a.py", []) == codec.names_digest("test_b.py", [])
    assert len(digest) == codec.HASH_BYTES


def test_evidence_is_added_to_the_question():
    base = checkout(a=SHA_A, b=SHA_A)
    files = checkout(a=SHA_B, b=SHA_A)
    question = over_xmlrpc(
        codec.question_columns(
            ("default", "3.13.1", ""), files, base=base, blocks={"a.py": [1]}
        )
    )
    evidence = over_xmlrpc(
        codec.evidence_columns(
            files=checkout(data=SHA_B), blocks={"data.py": [7], "b.py": [2, 3]}
        )
    )

    merged = over_xmlrpc(codec.supplied(question, evidence))

    assert codec.checkout_from(merged, {codec.checkout_digest(base): base}.get) == {
        **files,
        **checkout(data=SHA_B),
    }
    assert {
        path: list(checksums)
        for path, checksums in codec.blocks_from(merged, prefix="block_").items()
    } == {"a.py": [1], "b.py": [2, 3], "data.py": [7]}
    assert merged["environment"] == "default"
    assert codec.evidence_columns() == {}


def test_plan_asks_for_evidence():
    paths = ["a.py", "test_a.py"]
    complete = codec.plan_columns(bytes(2), {}, {}, paths=paths)
    needs_blocks = codec.plan_columns(
        bytes([codec.BLOCKS_WANTED | codec.BLOCKS_NEEDED, 0]), {}, {}, paths=paths
    )
    misses_a_file = codec.plan_columns(
        bytes(2), {}, {}, paths=paths, missing=codec.pack_strings(["b.py"])
    )
    only_wants = codec.plan_columns(
        bytes([codec.BLOCKS_WANTED, 0]), {}, {}, paths=paths
    )

    assert [
        codec.asks_for_evidence(over_xmlrpc(answer))
        for answer in (complete, needs_blocks, misses_a_file, only_wants)
    ] == [False, True, True, False]


RECORD_A = {"filename": "a.py", "fsha": SHA_A, "method_checksums": [10, -11]}
TESTS = {
    "test_a.py::test_1": {
        "deps": [
            {"filename": "test_a.py", "fsha": SHA_B, "method_checksums": [1, 2]},
            RECORD_A,
        ],
        "failed": False,
        "duration": 0.25,
        "forced": False,
    },
    "test_a.py::test_2": {
        "deps": [
            {"filename": "test_a.py", "fsha": SHA_B, "method_checksums": [1, 3]},
            RECORD_A,
        ],
        "failed": True,
        "duration": None,
        "forced": True,
    },
    "test_a.py::test_3": {"deps": []},
}


def test_results_stand_alone_and_name_each_fingerprint_once():
    fact = over_xmlrpc(codec.results_fact(TESTS))

    fingerprints, tests = codec.results_from(fact)

    assert [(path, key, list(checksums)) for path, key, checksums in fingerprints] == [
        ("test_a.py", codec.version_key(SHA_B), [1, 2]),
        ("a.py", codec.version_key(SHA_A), [10, -11]),
        ("test_a.py", codec.version_key(SHA_B), [1, 3]),
    ]
    assert tests == [
        ("test_a.py::test_1", 0.25, False, False, [0, 1]),
        ("test_a.py::test_2", None, True, True, [2, 1]),
        ("test_a.py::test_3", None, False, None, []),
    ]
    assert codec.unpack_strings(fact["paths"]) == ["test_a.py", "a.py"]
    # The number of XML values does not grow with the number of tests.
    one, three = (
        xmlrpc.client.dumps((codec.results_fact(tests),)).count("<value>")
        for tests in ({"test_a.py::test_1": TESTS["test_a.py::test_1"]}, TESTS)
    )
    assert one == three


def test_results_as_the_local_storage_takes_them():
    records = codec.results_as_records(over_xmlrpc(codec.results_fact(TESTS)))

    assert list(records) == list(TESTS)
    assert records["test_a.py::test_2"] == {
        "deps": [
            {"filename": "test_a.py", "fsha": SHA_B[:16], "method_checksums": [1, 3]},
            {"filename": "a.py", "fsha": SHA_A[:16], "method_checksums": [10, -11]},
        ],
        "duration": None,
        "failed": True,
        "forced": True,
    }
    assert math.isclose(records["test_a.py::test_1"]["duration"], 0.25)


def test_collected():
    files = {
        "tests/test_a.py": (
            ["tests/test_a.py::test_1", "tests/test_a.py::T::test_2"],
            True,
        ),
        "test_b.py": (["test_b.py::test_3"], False),
        "test_gone.py": ([], True),
    }
    versions = {"tests/test_a.py": codec.version_key(SHA_A)}

    fact = over_xmlrpc(codec.collected_fact(files, versions))

    # With the version of the file the tests were collected from, where it is known.
    assert codec.collected_from(fact) == {
        path: (*found, versions.get(path)) for path, found in files.items()
    }
    # A name travels without the path of its file.
    assert b"tests/test_a.py" not in codec.unpack(fact["names"])
    assert codec.collected_from(over_xmlrpc(codec.collected_fact(files))) == {
        path: (*found, None) for path, found in files.items()
    }


def test_blocks_fact_names_the_versions():
    files = checkout(a=SHA_A, b=SHA_B)

    fact = over_xmlrpc(codec.blocks_fact({"b.py": [5, 6], "a.py": None}, files))

    assert {
        key: list(checksums) for key, checksums in codec.blocks_of_fact(fact).items()
    } == {
        ("a.py", codec.version_key(SHA_A)): [],
        ("b.py", codec.version_key(SHA_B)): [5, 6],
    }


def test_run_finish_and_set_facts():
    files = checkout(a=SHA_A)
    run = over_xmlrpc(
        codec.run_fact(
            ("default", "3.13.1", "pytest 8.3"), files, client="3.0.0", ci=None
        )
    )
    finish = over_xmlrpc(codec.finish_fact(12.5, select=True, tests_all=3, exit=None))

    assert run["fact"] == "run" and "ci" not in run
    assert (run["environment"], run["python"], run["packages"]) == (
        "default",
        "3.13.1",
        "pytest 8.3",
    )
    assert codec.checkout_from(run) == files
    assert finish == {
        "fact": "finish",
        "duration": 12.5,
        "select": True,
        "tests_all": 3,
    }
    assert codec.set_fact("name", "value") == {
        "fact": "set",
        "name": "name",
        "value": "value",
    }
