"""The messages of protocol 2, as testmon.net and this client exchange them.

Three calls. `plan` asks which tests to run; `supply` hands over what the plan asked for
and gets a better one; `report` hands over the facts of the run. A message is an XML-RPC
struct; whatever repeats per file or per test travels as one packed column:

    a list of numbers   a little-endian array
    a list of strings   joined by newlines
    a list of lists     a flat column and a column of lengths

A column is compressed (zlib) and travels as bytes, which XML-RPC sends as base64: a
control character in a test id cannot break the XML. It is compressed by itself because
base64 hides what repeats from the gzip of the whole message. Content hashes do not
compress and are sent as they are.

A new column is a new key, and both sides ignore keys they do not know. Only the standard
library is used. The functions here turn the plain structures of the client (dicts by
file or test name) into columns and back; they know nothing about storage.
"""

import hashlib
import math
import sys
import zlib

from array import array

HASH_BYTES = 8  # of a file's content hash: the start of its git blob hash
ZLIB_LEVEL = 6
MAX_COLUMN_BYTES = 256 * 1024**2  # what a column may decompress to

# What to do with a test file: the low bits of its status byte in a plan. Two flags
# above them.
NO_KNOWN_TEST = 0  # no test of the file is known: pytest collects it as it would
SKIP = 1  # every test of the file is stable: it need not be collected
COLLECT = (
    2  # run the tests the plan names; deselect the rest if they are those expected
)
RUN_ALL = 3  # every test of the file has to run; none is named
STATUS_MASK = 0x03
BLOCKS_WANTED = 0x04  # the server lacks the blocks of this version: send them as a fact
BLOCKS_NEEDED = 0x08  # ... and with them this plan would be shorter

# Why a test runs. A plan of testmon.net names no stable test; a store that knows every
# test by name (the calls of db.DB) has that state too.
STABLE = 0
AFFECTED = 1  # a block it depends on changed, or it has no result yet
FAILED = 2  # its dependencies did not change, but it failed last time
NOT_JUDGED = 3  # the server lacks the blocks of a file to judge it

# Flags of a test in the `results` fact.
FLAG_FAILED = 0x01
FLAG_NOT_FORCED = 0x02  # the test had to run
FLAG_FORCED = 0x04  # it ran although it was stable

# The answers to `report`.
OK, LATER, STOP = "ok", "later", "stop"


def raw(value) -> bytes:
    """The bytes of a column, also when xmlrpc delivered an xmlrpc.client.Binary."""
    return bytes(getattr(value, "data", value))


def pack(data) -> bytes:
    """A column of bytes, compressed."""
    return zlib.compress(bytes(data), ZLIB_LEVEL)


def unpack(value) -> bytes:
    """The bytes of a column; a column that is missing is empty."""
    data = raw(value)
    if not data:
        return b""
    decompressor = zlib.decompressobj()
    column = decompressor.decompress(data, MAX_COLUMN_BYTES + 1)
    if len(column) > MAX_COLUMN_BYTES or not decompressor.eof:
        raise ValueError("a column that is too large or cut short")
    return column


def pack_ints(code, values) -> bytes:
    """`values` as a little-endian array of the type `code` (see the array module)."""
    column = values if isinstance(values, array) else array(code, values)
    if sys.byteorder == "big":
        column = array(code, column)
        column.byteswap()
    return pack(column.tobytes())


def unpack_ints(code, data) -> array:
    column = array(code)
    column.frombytes(unpack(data))
    if sys.byteorder == "big":
        column.byteswap()
    return column


def pack_strings(strings) -> bytes:
    strings = list(strings)
    if any("\n" in string for string in strings):
        raise ValueError("a newline in a name cannot be sent")
    return pack("\n".join(strings).encode("utf-8", "surrogateescape"))


def unpack_strings(data, count=None) -> list:
    """The strings of a column. `count` tells an empty column from one empty string."""
    data = unpack(data)
    if count == 0 or (count is None and not data):
        return []
    strings = data.decode("utf-8", "surrogateescape").split("\n")
    if count is not None and len(strings) != count:
        raise ValueError(f"{len(strings)} strings in a column of {count}")
    return strings


def sendable(name) -> bool:
    return "\n" not in name


def version_key(fsha) -> bytes:
    """HASH_BYTES that stand for one version of a file's content.

    The start of the hash the client has (git's blob hash, 40 hex digits). Another
    string is hashed, so that every fsha has a key.
    """
    if fsha is None:
        return bytes(HASH_BYTES)
    if isinstance(fsha, (bytes, bytearray)):
        return bytes(fsha[:HASH_BYTES]).ljust(HASH_BYTES, b"\0")
    fsha = str(fsha)
    if len(fsha) >= 2 * HASH_BYTES:
        try:
            return bytes.fromhex(fsha[: 2 * HASH_BYTES])
        except ValueError:
            pass
    return hashlib.blake2b(fsha.encode(), digest_size=HASH_BYTES).digest()


def version_text(key):
    """The key of a version as the server stores it; None for "no version"."""
    key = raw(key)
    return key.hex() if any(key) else None


def split_hashes(data) -> list:
    data = raw(data)
    return [data[i : i + HASH_BYTES] for i in range(0, len(data), HASH_BYTES)]


def file_of(test_name) -> str:
    return test_name.split("::", 1)[0]


#
# The checkout: every file the client looked at, with the key of its content
#
def checkout_digest(checkout) -> bytes:
    """Names one checkout ({path: key}); the same files with the same content, the same digest."""
    paths = sorted(checkout)
    digest = hashlib.blake2b(digest_size=HASH_BYTES)
    digest.update("\n".join(paths).encode("utf-8", "surrogateescape"))
    digest.update(b"\0")
    digest.update(b"".join(checkout[path] for path in paths))
    return digest.digest()


def checkout_columns(checkout, base=None) -> dict:
    """The checkout in full, or as its difference from `base` (a checkout the receiver has)."""
    if base is None:
        paths = sorted(checkout)
        return {
            "paths": pack_strings(paths),
            "hashes": b"".join(checkout[path] for path in paths),
        }
    changed = sorted(path for path, key in checkout.items() if base.get(path) != key)
    return {
        "base": checkout_digest(base),
        "paths": pack_strings(changed),
        "hashes": b"".join(checkout[path] for path in changed),
        "removed": pack_strings(sorted(set(base) - set(checkout))),
    }


def checkout_from(columns, load_base=None) -> dict:
    """{path: key} of a message. `load_base(digest)` returns the checkout a difference
    refers to, or None if it is not known; then this returns None too."""
    hashes = split_hashes(columns.get("hashes", b""))
    files = dict(zip(unpack_strings(columns.get("paths", b""), len(hashes)), hashes))
    if "base" not in columns:
        return files
    base = load_base(raw(columns["base"])) if load_base else None
    if base is None:
        return None
    checkout = dict(base)
    for path in unpack_strings(columns.get("removed", b"")):
        checkout.pop(path, None)
    checkout.update(files)
    return checkout


#
# Blocks: all block checksums of a version of a file
#
def blocks_columns(files_checksums, prefix="") -> dict:
    """files_checksums: {path: checksums of its blocks, None or empty if it cannot be parsed}."""
    paths = sorted(files_checksums)
    return {
        f"{prefix}paths": pack_strings(paths),
        f"{prefix}counts": pack_ints(
            "I", [len(files_checksums[path] or ()) for path in paths]
        ),
        f"{prefix}checksums": pack_ints(
            "i",
            [checksum for path in paths for checksum in files_checksums[path] or ()],
        ),
    }


def blocks_from(columns, prefix="") -> dict:
    counts = unpack_ints("I", columns.get(f"{prefix}counts", b""))
    paths = unpack_strings(columns.get(f"{prefix}paths", b""), len(counts))
    checksums = unpack_ints("i", columns.get(f"{prefix}checksums", b""))
    files_checksums, start = {}, 0
    for path, count in zip(paths, counts):
        files_checksums[path] = checksums[start : start + count]
        start += count
    return files_checksums


#
# plan and supply: the question, the plan, the evidence
#
def question_columns(  # pylint: disable=too-many-arguments
    environment,
    checkout,
    *,
    base=None,
    blocks=None,
    budget=None,
    client=None,
    collect=(),
    run=None,
) -> dict:
    """environment: (name, python version, packages as text).
    collect: files pytest collects whatever the plan says, because it was started for
    them; the plan then says which of their tests to run.
    run: the id of the run that asks."""
    name, python_version, packages = environment
    columns = {
        "environment": name,
        "python": python_version,
        "packages": packages_digest(packages),
        **checkout_columns(checkout, base),
    }
    if blocks:
        columns.update(blocks_columns(blocks, prefix="block_"))
    if collect:
        columns["collect"] = pack_strings(sorted(collect))
    if budget is not None:
        columns["budget_ms"] = int(budget * 1000)
    if client:
        columns["client"] = client
    if run:
        columns["run"] = run
    return columns


def packages_digest(packages) -> bytes:
    return hashlib.blake2b(
        (packages or "").encode("utf-8", "surrogateescape"), digest_size=HASH_BYTES
    ).digest()


def names_digest(path, names) -> bytes:
    """Names one set of tests of the file `path`, by their names without the path."""
    relative = sorted(name[len(path) :] for name in names if sendable(name))
    return hashlib.blake2b(
        "\n".join(relative).encode("utf-8", "surrogateescape"), digest_size=HASH_BYTES
    ).digest()


def asks_for_evidence(answer) -> bool:
    """Whether the plan (as columns) would be better with blocks or files it names."""
    return bool(unpack(answer.get("missing", b""))) or any(
        status & BLOCKS_NEEDED for status in unpack(answer.get("file_status", b""))
    )


def evidence_columns(files=None, blocks=None) -> dict:
    """What `supply` hands over: files the plan missed, as {path: key}, and all block
    checksums of files, as {path: checksums}."""
    columns = checkout_columns(files) if files else {}
    if blocks:
        columns.update(blocks_columns(blocks, prefix="block_"))
    return columns


def supplied(question, evidence) -> dict:
    """The question that was asked, with the evidence that came after it."""
    hashes = split_hashes(question.get("hashes", b""))
    files = dict(zip(unpack_strings(question.get("paths", b""), len(hashes)), hashes))
    files.update(checkout_from(evidence))
    blocks = {
        **blocks_from(question, prefix="block_"),
        **blocks_from(evidence, prefix="block_"),
    }
    # With a `base`, paths and hashes are the changed and the new files: more of them.
    merged = {**question, **checkout_columns(files)}
    if blocks:
        merged.update(blocks_columns(blocks, prefix="block_"))
    return merged


def plan_columns(statuses, named, expected, **scalars) -> dict:
    """statuses: one byte per file of the checkout, in the order of its sorted paths.
    named: {index of a file in that order: [(test name, state, duration), ...]}: the
    tests to run and, for a file without `expected`, the stable ones.
    expected: {index: names_digest of the tests of the file to deselect}."""
    files = sorted(set(named) | set(expected))
    tests = [test for index in files for test in named.get(index, ())]
    paths_of = scalars.pop("paths")
    return {
        "file_status": pack(statuses),
        "files": pack_ints("I", files),
        "digests": b"".join(expected.get(index, bytes(HASH_BYTES)) for index in files),
        "counts": pack_ints("I", [len(named.get(index, ())) for index in files]),
        "names": pack_strings(
            name[len(paths_of[index]) :]
            for index in files
            for name, _, _ in named.get(index, ())
        ),
        "states": pack(bytes(state for _, state, _ in tests)),
        "durations": pack_ints("f", [duration or 0.0 for _, _, duration in tests]),
        **scalars,
    }


class Plan:  # pylint: disable=too-many-instance-attributes
    """What `plan` answers, for the checkout of the question.

    files       {path: status} of the test files: SKIP, COLLECT or RUN_ALL
    tests       {test name: (state, duration)}: the tests to run that the plan names, in
                the files to COLLECT
    expected    {path: names_digest} of the files to COLLECT whose tests the store
                knows: of the tests that are deselected there. If the client collects
                other tests than those and the named ones, all of the file runs.
    deselect    {test name: duration}: the stable tests of the other files to COLLECT.
                What the client collects there beside them and `tests` is new, and runs.
    stable      {test name: duration} from a store that knows every test by name; None
                from testmon.net. With it the stable tests are deselected by name.
    wanted      the files whose blocks the store wants as a fact
    needed      those of them that would shorten this plan
    missing     files a result depends on that the checkout did not name
    challenge   names the question for `supply`, if evidence can improve the plan
    known_tests, known_seconds, stable_tests, stable_seconds: the totals
    settings    the project's values
    """

    def __init__(self):
        self.files = {}
        self.tests = {}
        self.expected = {}
        self.deselect = {}
        self.stable = None
        self.wanted = set()
        self.needed = set()
        self.missing = set()
        self.challenge = None
        self.known_tests = self.stable_tests = 0
        self.known_seconds = self.stable_seconds = 0.0
        self.settings = {}
        self.as_of = None
        self.packages_changed = False
        self.new_store = False
        self.unknown_base = False
        self.unknown_challenge = False
        self.all_files = None  # the files results depend on, where the store tells
        self.known_files = 0  # how many they are

    @property
    def complete(self):
        return not self.needed and not self.missing


def plan_from(columns, checkout) -> Plan:
    plan = Plan()
    plan.unknown_base = bool(columns.get("unknown_base"))
    plan.unknown_challenge = bool(columns.get("unknown_challenge"))
    if plan.unknown_base or plan.unknown_challenge:
        return plan
    paths = sorted(checkout)
    statuses = unpack(columns.get("file_status", b""))
    if len(statuses) != len(paths):
        raise ValueError(
            f"a plan about {len(statuses)} files for a checkout of {len(paths)}"
        )
    for path, status in zip(paths, statuses):
        if status & STATUS_MASK:
            plan.files[path] = status & STATUS_MASK
        if status & BLOCKS_WANTED:
            plan.wanted.add(path)
        if status & BLOCKS_NEEDED:
            plan.needed.add(path)
    files = unpack_ints("I", columns.get("files", b""))
    counts = unpack_ints("I", columns.get("counts", b""))
    digests = split_hashes(columns.get("digests", b""))
    states = unpack(columns.get("states", b""))
    names = iter(unpack_strings(columns.get("names", b""), len(states)))
    durations = unpack_ints("f", columns.get("durations", b""))
    position = 0
    for index, count, digest in zip(files, counts, digests):
        if any(digest):
            plan.expected[paths[index]] = digest
        for _ in range(count):
            name = paths[index] + next(names)
            if states[position] == STABLE:
                plan.deselect[name] = durations[position]
            else:
                plan.tests[name] = (states[position], durations[position])
            position += 1
    plan.missing = set(unpack_strings(columns.get("missing", b"")))
    if columns.get("challenge"):
        plan.challenge = raw(columns["challenge"])
    for total in ("known_tests", "stable_tests"):
        setattr(plan, total, int(columns.get(total) or 0))
    for total in ("known_seconds", "stable_seconds"):
        setattr(plan, total, float(columns.get(total) or 0))
    plan.known_files = int(columns.get("known_files") or 0)
    plan.settings = dict(columns.get("settings") or {})
    plan.as_of = columns.get("as_of")
    plan.packages_changed = bool(columns.get("packages_changed"))
    return plan


#
# report: the facts
#
def run_fact(environment, checkout, base=None, **metadata) -> dict:
    """Opens a run: the environment with its packages, the checkout, and what the client
    knows about itself (client version, git heads, CI)."""
    name, python_version, packages = environment
    return {
        "fact": "run",
        "environment": name,
        "python": python_version,
        "packages": packages or "",
        **{key: value for key, value in metadata.items() if value is not None},
        **checkout_columns(checkout, base),
    }


def blocks_fact(files_checksums, checkout) -> dict:
    """All block checksums of file versions that are new to the server."""
    columns = blocks_columns(files_checksums)
    columns["hashes"] = b"".join(checkout[path] for path in sorted(files_checksums))
    return {"fact": "blocks", **columns}


def blocks_of_fact(fact) -> dict:
    """{(path, key): checksums}"""
    files_checksums = blocks_from(fact)
    return {
        (path, key): files_checksums[path]
        for path, key in zip(sorted(files_checksums), split_hashes(fact["hashes"]))
    }


def collected_fact(files, versions=None) -> dict:
    """files: {test file: (names of the tests found in it, whether that is all of them)}.
    versions: {test file: key of the content it was collected from}.

    The receiver remembers a test it has no result of. The whole list of a file it keeps
    for that version of the file, and forgets the file's other tests for this run.
    """
    paths = sorted(files)
    versions = versions or {}
    return {
        "fact": "collected",
        "files": pack_strings(paths),
        "hashes": b"".join(versions.get(path) or bytes(HASH_BYTES) for path in paths),
        "counts": pack_ints("I", [len(files[path][0]) for path in paths]),
        "complete": pack(bytes(1 if files[path][1] else 0 for path in paths)),
        "names": pack_strings(
            name[len(path) :] for path in paths for name in files[path][0]
        ),
    }


def collected_from(fact) -> dict:
    """{test file: (names, whether they are all, the key of the file's version or None)}"""
    counts = unpack_ints("I", fact.get("counts", b""))
    paths = unpack_strings(fact.get("files", b""), len(counts))
    names = iter(unpack_strings(fact.get("names", b""), sum(counts)))
    complete = unpack(fact.get("complete", b"")).ljust(len(paths), b"\0")
    hashes = split_hashes(fact.get("hashes", b"")) + [b""] * len(paths)
    return {
        path: (
            [path + next(names) for _ in range(count)],
            bool(whole),
            key if any(key) else None,
        )
        for path, count, whole, key in zip(paths, counts, complete, hashes)
    }


def results_fact(tests) -> dict:  # pylint: disable=too-many-locals
    """The results of executed tests ({test name: DepsNOutcomes}) as a batch that stands
    alone: with its own table of files and of fingerprints, which the tests refer to."""
    file_index, fingerprint_index = {}, {}
    hashes = []
    fp_file, fp_len, checksums = array("I"), array("I"), array("i")
    n_deps, deps = array("I"), array("I")
    names, durations, flags = [], array("f"), bytearray()
    for name, outcome in tests.items():
        names.append(name)
        duration = outcome.get("duration")
        durations.append(math.nan if duration is None else duration)
        forced = outcome.get("forced")
        flags.append(
            (FLAG_FAILED if outcome.get("failed") else 0)
            | (FLAG_FORCED if forced else 0)
            | (FLAG_NOT_FORCED if forced is False else 0)
        )
        n_deps.append(len(outcome["deps"]))
        for record in outcome["deps"]:
            key = version_key(record.get("fsha"))
            file_key = (record["filename"], key)
            fingerprint = tuple(record["method_checksums"])
            if (file_key, fingerprint) not in fingerprint_index:
                if file_key not in file_index:
                    file_index[file_key] = len(file_index)
                    hashes.append(key)
                fingerprint_index[(file_key, fingerprint)] = len(fingerprint_index)
                fp_file.append(file_index[file_key])
                fp_len.append(len(fingerprint))
                checksums.extend(fingerprint)
            deps.append(fingerprint_index[(file_key, fingerprint)])
    return {
        "fact": "results",
        "names": pack_strings(names),
        "durations": pack_ints("f", durations),
        "flags": pack(flags),
        "n_deps": pack_ints("I", n_deps),
        "deps": pack_ints("I", deps),
        "fp_file": pack_ints("I", fp_file),
        "fp_len": pack_ints("I", fp_len),
        "checksums": pack_ints("i", checksums),
        "paths": pack_strings(path for path, _ in file_index),
        "hashes": b"".join(hashes),
    }


def results_from(fact):
    """(fingerprints, tests) of a `results` fact.

    fingerprints: [(path, key of the file version, checksums as an array)]
    tests: [(name, duration, failed, forced, [indexes into fingerprints])]
    """
    hashes = split_hashes(fact.get("hashes", b""))
    paths = unpack_strings(fact.get("paths", b""), len(hashes))
    checksums = unpack_ints("i", fact.get("checksums", b""))
    fingerprints, start = [], 0
    for file, length in zip(
        unpack_ints("I", fact.get("fp_file", b"")),
        unpack_ints("I", fact.get("fp_len", b"")),
    ):
        fingerprints.append(
            (paths[file], hashes[file], checksums[start : start + length])
        )
        start += length
    flags = unpack(fact.get("flags", b""))
    names = unpack_strings(fact.get("names", b""), len(flags))
    deps = unpack_ints("I", fact.get("deps", b""))
    tests, start = [], 0
    for name, duration, flag, count in zip(
        names,
        unpack_ints("f", fact.get("durations", b"")),
        flags,
        unpack_ints("I", fact.get("n_deps", b"")),
    ):
        forced = (
            True if flag & FLAG_FORCED else False if flag & FLAG_NOT_FORCED else None
        )
        tests.append(
            (
                name,
                None if math.isnan(duration) else duration,
                bool(flag & FLAG_FAILED),
                forced,
                list(deps[start : start + count]),
            )
        )
        start += count
    return fingerprints, tests


def results_as_records(fact) -> dict:
    """A `results` fact as {test name: DepsNOutcomes}, the form the local storage takes."""
    fingerprints, tests = results_from(fact)
    records = [
        {
            "filename": path,
            "fsha": version_text(key),
            "method_checksums": list(checksums),
        }
        for path, key, checksums in fingerprints
    ]
    return {
        name: {
            "deps": [records[index] for index in deps],
            "duration": duration,
            "failed": failed,
            "forced": forced,
        }
        for name, duration, failed, forced, deps in tests
    }


def finish_fact(duration, **counts) -> dict:
    return {
        "fact": "finish",
        "duration": duration,
        **{key: value for key, value in counts.items() if value is not None},
    }


def set_fact(name, value) -> dict:
    """A project-wide value; `value` is whatever XML-RPC carries."""
    return {"fact": "set", "name": name, "value": value}
