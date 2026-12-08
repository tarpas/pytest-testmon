"""The local storage: one SQLite file (.testmondata) with the last result of every test.

    environment  the packages and the Python the results of one --testmon-env are valid for.
                 Everything below belongs to one environment: the checksums of blocks come
                 from the Python that parsed the file.
    fp           a fingerprint: the checksums of the blocks of one file that a test executed.
                 Tests that executed the same blocks share it. It is `stale` when the file
                 no longer has all of these blocks.
    file         a source file, and the version (fsha) of it that the `stale` flags of its
                 fingerprints were computed for
    test         the outcome of a test and `deps`: the ids of its fingerprints, one for
                 each file it depends on
    dependency_set  fingerprints that many tests share: of the modules a test imports
                 without executing a line there (see testmon.imports). They follow from
                 the files the test executed, so few distinct sets exist.
    metadata     counters and settings

A test is affected by the changes when one of its fingerprints, or one of its set, is stale. To judge a file
is to compute `stale` for each of its fingerprints, by comparing it with the checksums of
the blocks the file has now. A run judges the files whose version on disk is not file.fsha
and stores the new version there, so a change is judged once: later runs only compare the
fsha.
"""

import json
import os
import sqlite3

from array import array
from contextlib import contextmanager

from testmon.common import FINGERPRINT_POLICY_SEPARATOR, TestExecutions
from testmon.process_code import CHECKUMS_ARRAY_TYPE

DATA_VERSION = 18

DEPS_ARRAY_TYPE = "I"  # the fingerprint ids of a test, 32 bits each

# In metadata from the first replaced or deleted test until finish_execution cleans up.
UNUSED_POSSIBLE = "None:unused_possible"


SCHEMA = """
    CREATE TABLE metadata (dataid TEXT PRIMARY KEY, data TEXT) WITHOUT ROWID;

    CREATE TABLE environment (
        id INTEGER PRIMARY KEY ASC,
        environment_name TEXT,
        system_packages TEXT,
        python_version TEXT,
        UNIQUE (environment_name, system_packages, python_version)
    );

    CREATE TABLE file (
        id INTEGER PRIMARY KEY,
        environment_id INTEGER NOT NULL REFERENCES environment(id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        fsha TEXT,  -- the version fp.stale is true for; NULL: to be judged
        UNIQUE (environment_id, path)
    );

    CREATE TABLE fp (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES file(id) ON DELETE CASCADE,
        checksums BLOB NOT NULL,  -- sorted, each once
        stale INTEGER NOT NULL DEFAULT 0,
        UNIQUE (file_id, checksums)
    );
    CREATE INDEX fp_stale ON fp (stale) WHERE stale = 1;

    -- The name of a test is the path of its file (file_id) followed by `name`, which
    -- starts with "::". Without deps (NULL) the test has no result that can be judged:
    -- it is affected until it runs.
    CREATE TABLE test (
        environment_id INTEGER NOT NULL REFERENCES environment(id) ON DELETE CASCADE,
        file_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        duration FLOAT,
        failed BIT,
        forced BIT,
        deps BLOB,
        dependency_set_id INTEGER,
        PRIMARY KEY (environment_id, file_id, name)
    ) WITHOUT ROWID;

    -- `digest` identifies the content: the files, their versions and the checksums.
    CREATE TABLE dependency_set (
        id INTEGER PRIMARY KEY,
        environment_id INTEGER NOT NULL REFERENCES environment(id) ON DELETE CASCADE,
        digest TEXT NOT NULL,
        deps BLOB NOT NULL,  -- the ids of its fingerprints, as in test.deps
        UNIQUE (environment_id, digest)
    );
"""


class TestmonDbException(Exception):
    pass


def connect(datafile, readonly=False):
    return sqlite3.connect(
        f"file:{datafile}{'?mode=ro' if readonly else ''}", uri=True, timeout=60
    )


def connection_options(connection):
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = OFF")
    connection.execute("PRAGMA foreign_keys = TRUE ")
    connection.row_factory = sqlite3.Row
    return connection


def check_data_version(connection, datafile, data_version):
    stored_data_version = connection.execute("PRAGMA user_version").fetchone()[0]

    if int(stored_data_version) == data_version:
        return connection, False

    connection.close()
    os.remove(datafile)
    connection = connect(datafile)
    connection = connection_options(connection)
    return connection, True


def split_test_name(test_name):
    """("tests/test_a.py", "::TestA::test_1"): the file of a test and the rest of its name."""
    path, separator, rest = test_name.partition("::")
    return path, separator + rest


def fingerprint_blob(checksums) -> bytes:
    return array(CHECKUMS_ARRAY_TYPE, sorted(set(checksums))).tobytes()


def blob_ints(blob, array_type):
    ints = array(array_type)
    ints.frombytes(blob)
    return ints


class DB:  # pylint: disable=too-many-public-methods
    def __init__(self, datafile, readonly=False):
        self._readonly = readonly
        file_exists = os.path.exists(datafile)

        connection = connect(datafile, readonly)
        connection, old_format = check_data_version(connection, datafile, DATA_VERSION)
        self.con = connection_options(connection)

        if (not file_exists) or old_format:
            self.con.executescript(SCHEMA)
            self.con.execute(f"PRAGMA user_version = {DATA_VERSION}")
            self.file_created = True
        else:
            self.file_created = False

        # The versions of the files on disk, as fetch_unknown_files got them. determine_tests
        # stores them with its verdicts.
        self._files_fshas = None

    def close(self):
        self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def _transaction(self, write=True):
        """Several statements that see one state of the database.

        With `write` it holds the write lock from its first statement. Python's sqlite3
        begins a transaction only before the first INSERT, UPDATE or DELETE, so another
        process could write between what is read here and what is written.
        """
        con = self.con
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield con
        except BaseException:
            con.rollback()
            raise
        con.commit()

    #
    # Which tests are affected
    #
    def all_filenames(self, exec_id=None):
        """The files that fingerprints exist for, in the environment or in any: a change
        of only these can affect a test."""
        return [
            row[0]
            for row in self.con.execute(
                """
                SELECT DISTINCT path FROM file f
                WHERE (environment_id = :exec_id OR :exec_id IS NULL)
                  AND EXISTS (SELECT 1 FROM fp WHERE file_id = f.id)
                """,
                {"exec_id": exec_id},
            )
        ]

    def fetch_unknown_files(self, files_fshas, exec_id) -> []:
        """The files whose fingerprints have to be judged: not known in the version on disk.

        files_fshas: {filename: fsha} of the files on disk.
        """
        self._files_fshas = dict(files_fshas)
        return [path for _, path in self._unknown_files(self.con, exec_id, files_fshas)]

    @staticmethod
    def _unknown_files(con, exec_id, files_fshas):
        return [
            (file_id, path)
            for file_id, path, fsha in con.execute(
                """
                SELECT id, path, fsha FROM file f
                WHERE environment_id = ?
                  AND EXISTS (SELECT 1 FROM fp WHERE file_id = f.id)
                """,
                [exec_id],
            )
            if fsha is None or files_fshas.get(path) != fsha
        ]

    def determine_tests(self, exec_id, files_mhashes):
        """The affected and the failing tests of the environment.

        files_mhashes: {filename: checksums of its blocks on disk, None for a missing file}
        of the files from fetch_unknown_files.
        """
        files_fshas, self._files_fshas = self._files_fshas, None
        with self._transaction(write=not self._readonly) as con:
            if not self._readonly:
                con.execute(
                    """
                    UPDATE test SET forced = NULL
                    WHERE environment_id = ? AND forced IS NOT NULL
                    """,
                    [exec_id],
                )
            stale = self._judge(con, exec_id, files_mhashes, files_fshas or {})
            if files_fshas is not None:
                # A file that is unknown and was not judged here: another run stored its
                # verdict on another content since fetch_unknown_files. This run has no
                # checksums of it, so all its fingerprints count as stale.
                for file_id, path in self._unknown_files(con, exec_id, files_fshas):
                    if path not in files_mhashes:
                        stale.update(
                            row[0]
                            for row in con.execute(
                                "SELECT id FROM fp WHERE file_id = ?", [file_id]
                            )
                        )

            affected = self._tests_with(con, exec_id, stale) if stale else []
            failing = []
            for test_name, failed, deps in con.execute(
                """
                SELECT f.path || t.name, t.failed, t.deps
                FROM test t JOIN file f ON f.id = t.file_id
                WHERE t.environment_id = ? AND (t.failed = 1 OR t.deps IS NULL)
                """,
                [exec_id],
            ):
                if deps is None:
                    affected.append(test_name)
                if failed:
                    failing.append(test_name)

        return {"affected": affected, "failing": failing}

    @staticmethod
    def _tests_with(con, exec_id, stale):
        """The tests that have one of the `stale` fingerprints, themselves or in their set."""
        stale_sets = {
            set_id
            for set_id, deps in con.execute(
                "SELECT id, deps FROM dependency_set WHERE environment_id = ?",
                [exec_id],
            )
            if not stale.isdisjoint(blob_ints(deps, DEPS_ARRAY_TYPE))
        }
        return [
            test_name
            for test_name, deps, set_id in con.execute(
                """
                SELECT f.path || t.name, t.deps, t.dependency_set_id
                FROM test t JOIN file f ON f.id = t.file_id
                WHERE t.environment_id = ? AND t.deps IS NOT NULL
                """,
                [exec_id],
            )
            if set_id in stale_sets
            or not stale.isdisjoint(blob_ints(deps, DEPS_ARRAY_TYPE))
        ]

    def _judge(self, con, exec_id, files_mhashes, files_fshas):
        """Compute fp.stale for the given files of the environment; return the ids of all
        its stale fingerprints."""
        stale = {
            row[0]
            for row in con.execute(
                """
                SELECT fp.id FROM fp JOIN file f ON f.id = fp.file_id
                WHERE fp.stale = 1 AND f.environment_id = ?
                """,
                [exec_id],
            )
        }
        for filename, mhashes in files_mhashes.items():
            file = con.execute(
                "SELECT id, fsha FROM file WHERE environment_id = ? AND path = ?",
                [exec_id, filename],
            ).fetchone()
            if file is None:
                continue
            file_id, known_fsha = file
            # One set per file, built once: building it for each fingerprint again is
            # quadratic for a file with many tests (issue #292).
            checksums = frozenset(mhashes) if mhashes else None
            verdicts = []
            for fp_id, blob, was_stale in con.execute(
                "SELECT id, checksums, stale FROM fp WHERE file_id = ?", [file_id]
            ).fetchall():
                is_stale = not (
                    checksums
                    and checksums.issuperset(blob_ints(blob, CHECKUMS_ARRAY_TYPE))
                )
                if is_stale:
                    stale.add(fp_id)
                else:
                    stale.discard(fp_id)
                if is_stale != bool(was_stale):
                    verdicts.append((is_stale, fp_id))
            if self._readonly:
                continue
            con.executemany("UPDATE fp SET stale = ? WHERE id = ?", verdicts)
            fsha = files_fshas.get(filename)
            if fsha != known_fsha:
                con.execute("UPDATE file SET fsha = ? WHERE id = ?", [fsha, file_id])
        return stale

    def filenames(self, exec_id):
        """The files that the tests of the environment depend on."""
        file_ids = set()
        all_deps = []
        with self._transaction(write=False) as con:
            for file_id, deps in con.execute(
                "SELECT file_id, deps FROM test WHERE environment_id = ?", [exec_id]
            ):
                if deps is None:
                    file_ids.add(file_id)  # not run yet: depends on its own file
                else:
                    all_deps.append(deps)
            all_deps.extend(
                deps
                for (deps,) in con.execute(
                    """
                    SELECT deps FROM dependency_set
                    WHERE id IN (
                        SELECT dependency_set_id FROM test WHERE environment_id = ?
                    )
                    """,
                    [exec_id],
                )
            )
            fp_ids = set(blob_ints(b"".join(all_deps), DEPS_ARRAY_TYPE))
            file_ids.update(
                file_id
                for fp_id, file_id in con.execute(
                    """
                    SELECT fp.id, fp.file_id FROM file f JOIN fp ON fp.file_id = f.id
                    WHERE f.environment_id = ?
                    """,
                    [exec_id],
                )
                if fp_id in fp_ids
            )
            return sorted(
                path
                for file_id, path in con.execute(
                    "SELECT id, path FROM file WHERE environment_id = ?", [exec_id]
                )
                if file_id in file_ids
            )

    def all_test_executions(self, exec_id):
        return {
            row[0]: {"duration": row[1], "failed": row[2], "forced": row[3]}
            for row in self.con.execute(
                """
                SELECT f.path || t.name, t.duration, t.failed, t.forced
                FROM test t JOIN file f ON f.id = t.file_id
                WHERE t.environment_id = ?
                """,
                (exec_id,),
            )
        }

    #
    # Results
    #
    def insert_test_file_fps(
        self, tests_deps_n_outcomes: TestExecutions, exec_id=None, dependency_sets=None
    ):
        """Store the result of each test, in place of the one it had.

        dependency_sets: {digest: [dependency records]}; a test refers to one with
        deps_n_outcomes["dependency_set"] = digest.
        """
        assert exec_id
        with self._transaction() as con:
            files = {}  # filename: [id, fsha]
            fps = {}  # (file id, checksums): id
            set_ids = {}  # digest: id
            rows = []
            for test_name, deps_n_outcomes in tests_deps_n_outcomes.items():
                deps = self._deps(con, files, fps, exec_id, deps_n_outcomes["deps"])
                digest = deps_n_outcomes.get("dependency_set")
                if digest and digest not in set_ids:
                    set_ids[digest] = self._dependency_set_id(
                        con, files, fps, exec_id, digest, dependency_sets[digest]
                    )

                path, name = split_test_name(test_name)
                rows.append(
                    (
                        exec_id,
                        self._file(con, files, exec_id, path)[0],
                        name,
                        deps_n_outcomes.get("duration", None),
                        1 if deps_n_outcomes.get("failed") else 0,
                        deps_n_outcomes.get("forced", None),
                        deps,
                        set_ids.get(digest),
                    )
                )
            con.executemany(
                "INSERT OR REPLACE INTO test VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows
            )
            self._mark_unused_possible(con)

    def _deps(self, con, files, fps, exec_id, records):
        """The ids of the fingerprints in `records`, created if new, as test.deps has them."""
        fp_ids = set()
        for record in records:
            fsha = record.get("fsha")
            if fsha is None:
                # Taken from no version of the file (the plugin records a test that
                # did not run yet like this): nothing to judge later.
                return None
            file = self._file(con, files, exec_id, record["filename"])
            self._recorded_at(con, file, fsha)
            key = (file[0], fingerprint_blob(record["method_checksums"]))
            if key not in fps:
                fps[key] = self._fp_id(con, *key, holds=file[1] == fsha)
            fp_ids.add(fps[key])
        return array(DEPS_ARRAY_TYPE, sorted(fp_ids)).tobytes()

    def _dependency_set_id(self, con, files, fps, exec_id, digest, records):
        """The id of the set, created if new."""
        # Also for a set that exists: its fingerprints were taken from the versions on
        # disk, which the files have to know (see _recorded_at).
        deps = self._deps(con, files, fps, exec_id, records)
        row = con.execute(
            "SELECT id FROM dependency_set WHERE environment_id = ? AND digest = ?",
            [exec_id, digest],
        ).fetchone()
        if row:
            return row[0]
        return con.execute(
            "INSERT INTO dependency_set (environment_id, digest, deps) VALUES (?, ?, ?)",
            [exec_id, digest, deps],
        ).lastrowid

    @staticmethod
    def _file(con, files, exec_id, filename):
        """[id, fsha] of the file, created if new; `files` remembers it for the transaction."""
        if filename not in files:
            row = con.execute(
                "SELECT id, fsha FROM file WHERE environment_id = ? AND path = ?",
                [exec_id, filename],
            ).fetchone()
            if row is None:
                cursor = con.execute(
                    "INSERT INTO file (environment_id, path) VALUES (?, ?)",
                    [exec_id, filename],
                )
                row = (cursor.lastrowid, None)
            files[filename] = list(row)
        return files[filename]

    @staticmethod
    def _recorded_at(con, file, fsha):
        """Keep file.fsha true when a fingerprint taken from version `fsha` is added.

        A fingerprint taken from the version in file.fsha is not stale there, so nothing
        changes. A file without fingerprints takes the version of its first one. With a
        fingerprint from another version, the `stale` flags of the file no longer belong
        to one version: file.fsha becomes NULL and the next run judges the file.
        """
        file_id, known_fsha = file
        if known_fsha == fsha:
            return
        has_fps = con.execute(
            "SELECT EXISTS (SELECT 1 FROM fp WHERE file_id = ?)", [file_id]
        ).fetchone()[0]
        if has_fps and known_fsha is None:
            return
        file[1] = None if has_fps else fsha
        con.execute("UPDATE file SET fsha = ? WHERE id = ?", [file[1], file_id])

    @staticmethod
    def _fp_id(con, file_id, checksums, holds):
        """The id of the fingerprint, created if new. `holds`: it was taken from the
        version of the file that fp.stale is about."""
        row = con.execute(
            "SELECT id, stale FROM fp WHERE file_id = ? AND checksums = ?",
            [file_id, checksums],
        ).fetchone()
        if row:
            if row[1] and holds:
                # Judged stale for this very version: an empty fingerprint, of a file
                # without blocks. Judging cannot tell such a file from one with a syntax
                # error; a test that ran with it can.
                con.execute("UPDATE fp SET stale = 0 WHERE id = ?", [row[0]])
            return row[0]
        return con.execute(
            "INSERT INTO fp (file_id, checksums) VALUES (?, ?)", [file_id, checksums]
        ).lastrowid

    def delete_test_executions(self, test_names, exec_id):
        if not test_names:
            return
        with self._transaction() as con:
            deleted = con.executemany(
                """
                DELETE FROM test
                WHERE environment_id = :exec_id
                  AND file_id = (
                    SELECT id FROM file WHERE environment_id = :exec_id AND path = :path
                  )
                  AND name = :name
                """,
                [
                    dict(
                        zip(("path", "name"), split_test_name(test_name)),
                        exec_id=exec_id,
                    )
                    for test_name in test_names
                ],
            ).rowcount
            if deleted:
                self._mark_unused_possible(con)

    @staticmethod
    def _mark_unused_possible(con):
        """Note, with the change itself, that fingerprints may have lost their last test.

        The note is in the database, so that the cleanup a killed run did not get to is
        done by the next run.
        """
        con.execute(
            "INSERT OR IGNORE INTO metadata VALUES (?, 'true')", [UNUSED_POSSIBLE]
        )

    def finish_execution(self, exec_id, duration=None, select=True):  # pylint: disable=unused-argument
        self.update_saving_stats(exec_id, select)
        with self._transaction() as con:
            marked = con.execute(
                "DELETE FROM metadata WHERE dataid = ?", [UNUSED_POSSIBLE]
            ).rowcount
            if marked:
                self._delete_unused(con)

    @staticmethod
    def _delete_unused(con):
        """Delete the sets and the fingerprints that no test has, and the files that
        nothing refers to."""
        cursor = con.cursor()
        cursor.row_factory = (
            None  # plain tuples: all tests and fingerprints are read here
        )
        cursor.execute(
            """
            DELETE FROM dependency_set
            WHERE id NOT IN (
                SELECT dependency_set_id FROM test WHERE dependency_set_id IS NOT NULL
            )
            """
        )
        all_deps = [
            deps
            for (deps,) in cursor.execute(
                """
                SELECT deps FROM test WHERE deps IS NOT NULL
                UNION ALL SELECT deps FROM dependency_set
                """
            )
        ]
        used = set(blob_ints(b"".join(all_deps), DEPS_ARRAY_TYPE))
        unused = {fp_id for (fp_id,) in cursor.execute("SELECT id FROM fp")} - used
        cursor.executemany(
            "DELETE FROM fp WHERE id = ?", [(fp_id,) for fp_id in sorted(unused)]
        )
        cursor.execute(
            """
            DELETE FROM file
            WHERE id NOT IN (SELECT file_id FROM fp)
              AND id NOT IN (SELECT file_id FROM test)
            """
        )

    #
    # Savings
    #
    def fetch_current_run_stats(self, exec_id):
        # forced: NULL for a test that did not run, 1 for one that ran although it was not
        # affected. Both count as saved (or as what could be saved). The record that pytest
        # collected a file (COLLECTED in testmon_core) is no test.
        run_all_tests, run_all_time, run_saved_tests, run_saved_time = self.con.execute(
            """
            SELECT
                count(*),
                sum(duration),
                count(CASE WHEN forced IS NOT 0 THEN 1 END),
                sum(CASE WHEN forced IS NOT 0 THEN duration END)
            FROM test
            WHERE environment_id = ? AND name != '::<collected>'
            """,
            (exec_id,),
        ).fetchone()

        return (
            run_saved_time,
            run_all_time,
            run_saved_tests,
            run_all_tests,
        )

    def update_saving_stats(self, exec_id, select):
        (
            run_saved_time,
            run_all_time,
            run_saved_tests,
            run_all_tests,
        ) = self.fetch_current_run_stats(exec_id)

        attribute_prefix = "" if select else "potential_"
        self.increment_attributes(
            {
                f"{attribute_prefix}time_saved": run_saved_time,
                f"{attribute_prefix}time_all": run_all_time,
                f"{attribute_prefix}tests_saved": run_saved_tests,
                f"{attribute_prefix}tests_all": run_all_tests,
            },
            exec_id=None,
        )

    def fetch_saving_stats(self, exec_id, select):
        (
            run_saved_time,
            run_all_time,
            run_saved_tests,
            run_all_tests,
        ) = self.fetch_current_run_stats(exec_id)
        attribute_prefix = "" if select else "potential_"
        total_saved_time = self.fetch_attribute(
            attribute=f"{attribute_prefix}time_saved", default=0, exec_id=None
        )
        total_all_time = self.fetch_attribute(
            attribute=f"{attribute_prefix}time_all", default=0, exec_id=None
        )
        total_saved_tests = self.fetch_attribute(
            attribute=f"{attribute_prefix}tests_saved", default=0, exec_id=None
        )
        total_all_tests = self.fetch_attribute(
            attribute=f"{attribute_prefix}tests_all", default=0, exec_id=None
        )

        return (
            run_saved_time,
            run_all_time,
            run_saved_tests,
            run_all_tests,
            total_saved_time,
            total_all_time,
            total_saved_tests,
            total_all_tests,
        )

    #
    # Metadata
    #
    def write_attribute(self, attribute, data, exec_id=None):
        dataid = f"{exec_id}:{attribute}"
        with self.con as con:
            con.execute(
                "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                [dataid, json.dumps(data)],
            )

    def fetch_attribute(self, attribute, default=None, exec_id=None):
        cursor = self.con.execute(
            "SELECT data FROM metadata WHERE dataid=?",
            [f"{exec_id}:{attribute}"],
        )
        result = cursor.fetchone()
        if result:
            return json.loads(result[0])
        return default

    def increment_attributes(self, attributes_to_increment, exec_id=None):
        def sum_with_none(*to_sum):
            return sum(filter(None, to_sum))

        for attribute_name in attributes_to_increment:
            dataid = f"{exec_id}:{attribute_name}"
            old_value = self.fetch_attribute(
                attribute=attribute_name, default=0, exec_id=exec_id
            )
            with self.con as con:
                con.execute(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                    [
                        dataid,
                        sum_with_none(
                            old_value, attributes_to_increment[attribute_name]
                        ),
                    ],
                )

    #
    # Environments
    #
    def fetch_or_create_environment(
        self, environment_name, system_packages, python_version
    ):
        # A local store replaces the environment on a package change. Keep a
        # separate slot per tracking policy so concurrent runs with different
        # policies (including an older client) cannot delete each other's tests.
        packages, separator, policy = system_packages.partition(
            FINGERPRINT_POLICY_SEPARATOR
        )
        if separator:
            environment_name += separator + policy
            system_packages = packages
        with self.con as con:
            con.execute("BEGIN IMMEDIATE TRANSACTION")
            cursor = con.cursor()
            environment = cursor.execute(
                """
                SELECT
                id, environment_name, system_packages, python_version
                FROM environment
                WHERE environment_name = ?
                ORDER BY id DESC
                """,
                (environment_name,),
            ).fetchone()  # TODO to pick best environment of many with the same name, we would need to fetch all.

            if environment:
                environment_id = environment["id"]
                packages_changed = (
                    environment["system_packages"] != system_packages
                    or environment["python_version"] != python_version
                )
            else:
                packages_changed = False
            if not environment:
                try:
                    cursor.execute(
                        """
                        INSERT INTO environment (environment_name, system_packages, python_version)
                        VALUES (?, ?, ?)
                        """,
                        (
                            environment_name,
                            system_packages,
                            python_version,
                        ),
                    )
                    environment_id = cursor.lastrowid
                except sqlite3.IntegrityError:
                    environment = con.execute(
                        """
                        SELECT
                        id as id, environment_name as name, system_packages as packages
                        FROM environment
                        WHERE environment_name = ?
                        """,
                        (environment_name,),
                    ).fetchone()
                    environment_id = environment["id"]
            elif packages_changed:
                cursor.execute(
                    """
                    INSERT INTO environment (environment_name, system_packages, python_version)
                    VALUES (?, ?, ?)
                    """,
                    (environment_name, system_packages, python_version),
                )
                new_environment_id = cursor.lastrowid
                # Its files, fingerprints and tests go with it (ON DELETE CASCADE).
                cursor.execute(
                    "DELETE FROM environment WHERE id = ?", (environment_id,)
                )
                environment_id = new_environment_id

            return environment_id, packages_changed

    def initiate_execution(  # pylint: disable= R0913 W0613
        self,
        environment_name: str,
        system_packages: str,
        python_version: str,
        execution_metadata: dict,  # pylint: disable=unused-argument
    ) -> [int, list]:  # exec_id  # changed_file_data  # future_string2
        exec_id, packages_changed = self.fetch_or_create_environment(
            environment_name, system_packages, python_version
        )
        return {
            "exec_id": exec_id,
            "filenames": self.all_filenames(exec_id),
            "packages_changed": packages_changed,
            # insert_test_file_fps accepts dependency_sets
            "dependency_sets": True,
        }
