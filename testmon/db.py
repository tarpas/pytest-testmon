import json
import os
import sqlite3

from collections import namedtuple
from functools import lru_cache

from testmon.common import TestExecutions
from testmon.process_code import blob_to_checksums, checksums_to_blob

DATA_VERSION = 16

ChangedFileData = namedtuple(
    "ChangedFileData", "filename name method_checksums id failed"
)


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
    connection.execute("PRAGMA recursive_triggers = TRUE ")
    connection.row_factory = sqlite3.Row
    return connection


def check_fingerprint_db(
    files_methods_checksums: dict[str, frozenset], file_name, fingerprint
) -> bool:
    """Whether the current version of `file_name` still has every block of `fingerprint`."""
    checksums = files_methods_checksums.get(file_name)
    return bool(checksums) and checksums.issuperset(fingerprint)


def check_data_version(connection, datafile, data_version):
    stored_data_version = connection.execute("PRAGMA user_version").fetchone()[0]

    if int(stored_data_version) == data_version:
        return connection, False

    connection.close()
    os.remove(datafile)
    connection = connect(datafile)
    connection = connection_options(connection)
    return connection, True


class DB:  # pylint: disable=too-many-public-methods
    def __init__(self, datafile, readonly=False):
        self._readonly = readonly
        file_exists = os.path.exists(datafile)

        connection = connect(datafile, readonly)
        connection, old_format = check_data_version(
            connection, datafile, self.version_compatibility()
        )
        self.con = connection_options(connection)

        if (not file_exists) or old_format:
            self.init_tables()
            self.file_created = True
        else:
            self.file_created = False

        self.con.executescript(self._local_temp_tables_statement())

    def version_compatibility(self):
        return DATA_VERSION

    def close(self):
        self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _test_execution_fk_column(self) -> str:
        return "environment_id"

    def _test_execution_fk_table(self) -> str:
        return "environment"

    # A test is linked to its fingerprints directly (test_execution_file_fp) and
    # through its dependency set, which many tests share (import dependencies).
    # Queries over the links run once per source: (tables, join condition), with
    # the aliases te, te_ffp and f.
    DIRECT_LINKS = (
        "test_execution_file_fp te_ffp",
        "te.id = te_ffp.test_execution_id AND te_ffp.fingerprint_id = f.id",
    )
    SET_LINKS = (
        "test_execution_dependency_set te_ds, dependency_set_file_fp te_ffp",
        "te.id = te_ds.test_execution_id AND "
        "te_ds.dependency_set_id = te_ffp.dependency_set_id AND "
        "te_ffp.fingerprint_id = f.id",
    )

    def _link_sources(self):
        return (self.DIRECT_LINKS, self.SET_LINKS)

    def _link_tables(self):
        """The tables that link a test to its dependencies."""
        if self.SET_LINKS in self._link_sources():
            return ("test_execution_file_fp", "test_execution_dependency_set")
        return ("test_execution_file_fp",)

    def _select_links(self, con, query, parameters):
        """Rows of `query` over every link source; it has the placeholders
        {link_tables} and {link_on}."""
        for link_tables, link_on in self._link_sources():
            yield from con.execute(
                query.format(link_tables=link_tables, link_on=link_on), parameters
            )

    def update_mtimes(self, new_mtimes):
        with self.con as con:
            con.executemany(
                "UPDATE file_fp SET mtime=?, fsha=? WHERE id = ?", new_mtimes
            )

    def finish_execution(self, exec_id, duration=None, select=True):  # pylint: disable=unused-argument
        self.update_saving_stats(exec_id, select)
        self.fetch_or_create_file_fp.cache_clear()
        with self.con as con:
            self.vacuum_file_fp(con)

    def vacuum_file_fp(self, con):
        # Members go with their set (ON DELETE CASCADE).
        con.execute(
            """ DELETE FROM dependency_set
                WHERE id NOT IN (
                    SELECT dependency_set_id FROM test_execution_dependency_set) """
        )
        con.execute(
            """ DELETE FROM file_fp
                WHERE id NOT IN (
                    SELECT fingerprint_id FROM test_execution_file_fp)
                AND id NOT IN (
                    SELECT fingerprint_id FROM dependency_set_file_fp) """
        )

    def fetch_current_run_stats(self, exec_id):
        with self.con as con:
            cursor = con.cursor()
            run_saved_tests, run_saved_time = cursor.execute(
                f"""
                    SELECT count(*), sum(te.duration) FROM test_execution te
                    WHERE te.forced IS NOT False
                    AND te.{self._test_execution_fk_column()} = ?
                """,
                (exec_id,),
            ).fetchone()
            run_all_tests, run_all_time = cursor.execute(
                f"""
                    SELECT count(*), sum(te.duration) FROM test_execution te
                    WHERE te.{self._test_execution_fk_column()} = ?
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

    @lru_cache(1000)
    def fetch_or_create_file_fp(self, filename, fsha, method_checksums):  # pylint: disable=R0801
        cursor = self.con.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO file_fp
                (filename, method_checksums, fsha)
                VALUES (?, ?, ?)
                """,
                (filename, method_checksums, fsha),
            )

            fingerprint_id = cursor.lastrowid
        except sqlite3.IntegrityError:  # rather fetching existing fingerprint
            fingerprint_id, *_ = cursor.execute(
                """
                SELECT
                    id
                FROM
                    file_fp
                WHERE
                    filename = ? AND fsha = ? AND method_checksums = ?
                """,
                (filename, fsha, method_checksums),
            ).fetchone()

        return fingerprint_id

    def _insert_test_execution(  # pylint: disable=too-many-arguments
        self,
        con,
        exec_id: int,
        test_name: "str",
        duration: "float",
        failed: "bool",
        forced: bool,
    ) -> int:
        cursor = con.cursor()
        cursor.execute(
            f"""
                INSERT INTO test_execution
                ({self._test_execution_fk_column()}, test_name, duration, failed, forced)
                VALUES (?, ?, ?, ?, ?)
                """,
            (
                exec_id,
                test_name,
                duration,
                1 if failed else 0,
                forced,
            ),
        )
        return cursor.lastrowid

    def _fetch_or_create_dependency_sets(self, cursor, dependency_sets):
        """{digest: id} of the sets, creating the ones not stored yet."""
        ids = {}
        for digest, records in dependency_sets.items():
            row = cursor.execute(
                "SELECT id FROM dependency_set WHERE digest = ?", (digest,)
            ).fetchone()
            if row:
                ids[digest] = row[0]
                continue
            cursor.execute("INSERT INTO dependency_set (digest) VALUES (?)", (digest,))
            ids[digest] = set_id = cursor.lastrowid
            cursor.executemany(
                "INSERT OR IGNORE INTO dependency_set_file_fp VALUES (?, ?)",
                [
                    (
                        set_id,
                        self.fetch_or_create_file_fp(
                            record["filename"],
                            record["fsha"],
                            checksums_to_blob(record["method_checksums"]),
                        ),
                    )
                    for record in records
                ],
            )
        return ids

    def insert_test_file_fps(
        self, tests_deps_n_outcomes: TestExecutions, exec_id=None, dependency_sets=None
    ):
        """dependency_sets: {digest: [dependency records]}; a test refers to one
        with deps_n_outcomes["dependency_set"] = digest."""
        assert exec_id
        with self.con as con:
            cursor = con.cursor()
            set_ids = self._fetch_or_create_dependency_sets(
                cursor, dependency_sets or {}
            )

            for table in self._link_tables():
                cursor.executemany(
                    f"DELETE FROM {table} "
                    f"WHERE test_execution_id in "
                    f"      (SELECT id FROM test_execution WHERE {self._test_execution_fk_column()}=? AND test_name=?)",
                    [(exec_id, test_name) for test_name in tests_deps_n_outcomes],
                )

            cursor.executemany(
                f"DELETE FROM test_execution WHERE {self._test_execution_fk_column()}=? AND test_name=?",
                [(exec_id, test_name) for test_name in tests_deps_n_outcomes],
            )

            test_execution_file_fps = []
            test_execution_sets = []
            for test_name, deps_n_outcomes in tests_deps_n_outcomes.items():
                te_id = self._insert_test_execution(
                    con,
                    exec_id,
                    test_name,
                    deps_n_outcomes.get("duration", None),
                    deps_n_outcomes.get("failed", None),
                    deps_n_outcomes.get("forced", None),
                )

                if deps_n_outcomes.get("dependency_set"):
                    test_execution_sets.append(
                        (te_id, set_ids[deps_n_outcomes["dependency_set"]])
                    )
                fingerprints = deps_n_outcomes["deps"]
                files_fshas = set()
                for record in fingerprints:
                    fingerprint_id = self.fetch_or_create_file_fp(
                        record["filename"],
                        record["fsha"],
                        checksums_to_blob(record["method_checksums"]),
                    )

                    test_execution_file_fps.append((te_id, fingerprint_id))
                    files_fshas.add((record["filename"], record["fsha"]))
            if test_execution_sets:
                cursor.executemany(
                    "INSERT INTO test_execution_dependency_set VALUES (?, ?)",
                    test_execution_sets,
                )
            if test_execution_file_fps:
                cursor.executemany(
                    "INSERT INTO test_execution_file_fp VALUES (?, ?)",
                    test_execution_file_fps,
                )
                self.fetch_or_create_file_fp.cache_clear()
                self.insert_into_suite_files_fshas(con, exec_id, files_fshas)

    def insert_into_suite_files_fshas(self, con, exec_id, files_fshas):
        pass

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
            return json.loads(result[0])  # zlib.decompress(result[0]).decode('utf-8)'))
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

    def _create_metadata_statement(self) -> str:
        return """CREATE TABLE metadata (dataid TEXT PRIMARY KEY, data TEXT);"""

    def _create_environment_statement(self) -> str:
        return """
                CREATE TABLE environment (
                id INTEGER PRIMARY KEY ASC,
                environment_name TEXT,
                system_packages TEXT,
                python_version TEXT,
                UNIQUE (environment_name, system_packages, python_version)
            );"""

    def _create_test_execution_statement(self) -> str:  # pylint: disable=invalid-name
        return f"""
                CREATE TABLE test_execution (
                id INTEGER PRIMARY KEY ASC,
                {self._test_execution_fk_column()} INTEGER,
                test_name TEXT,
                duration FLOAT,
                failed BIT,
                forced BIT,
                FOREIGN KEY({self._test_execution_fk_column()}) REFERENCES {self._test_execution_fk_table()}(id) ON DELETE CASCADE);
                CREATE INDEX test_execution_fk_name ON test_execution ({self._test_execution_fk_column()}, test_name);
            """

    def _create_temp_tables_statement(self) -> str:
        return ""

    def _local_temp_tables_statement(self) -> str:
        return """
                CREATE TEMPORARY TABLE changed_files_fshas (exec_id INTEGER, filename TEXT, fsha TEXT);
                CREATE INDEX changed_files_fshas_mcall ON changed_files_fshas (exec_id, filename, fsha);

                CREATE TEMPORARY TABLE changed_files_mhashes (exec_id INTEGER, filename TEXT, mhashes BLOB);
                CREATE INDEX changed_files_mhashes_eid ON changed_files_mhashes (exec_id);
        """

    def _create_file_fp_statement(self) -> str:
        return """
            CREATE TABLE file_fp
            (
                id INTEGER PRIMARY KEY,
                filename TEXT,
                method_checksums BLOB,
                mtime FLOAT,
                fsha TEXT,
                UNIQUE (filename, fsha, method_checksums)
            );"""

    def _create_test_execution_ffp_statement(  # pylint: disable=invalid-name
        self,
    ) -> str:
        return """
            CREATE TABLE test_execution_file_fp (
                test_execution_id INTEGER,
                fingerprint_id INTEGER,
                PRIMARY KEY (test_execution_id, fingerprint_id),
                FOREIGN KEY(test_execution_id) REFERENCES test_execution(id) ON DELETE CASCADE,
                FOREIGN KEY(fingerprint_id) REFERENCES file_fp(id)
            ) WITHOUT ROWID;
            -- Index the child key used when deleting orphaned fingerprints.
            CREATE INDEX test_execution_file_fp_fingerprint_id ON test_execution_file_fp (fingerprint_id);
            -- the following table stores the same data coarsely, but is used for faster queries
            CREATE TABLE suite_execution_file_fsha (
                suite_execution_id INTEGER,
                filename TEXT,
                fsha text,
                FOREIGN KEY(suite_execution_id) REFERENCES suite_execution(id) ON DELETE CASCADE
                );
                CREATE UNIQUE INDEX sefch_suite_id_filename_sha ON suite_execution_file_fsha(suite_execution_id, filename, fsha);
            """

    def _create_dependency_set_statement(self) -> str:
        return """
            -- A set of fingerprints shared by many tests: the modules a test
            -- imports without executing a line there depend on the files it
            -- executed, so few distinct sets exist. digest identifies the content.
            CREATE TABLE dependency_set (
                id INTEGER PRIMARY KEY,
                digest TEXT UNIQUE
            );
            CREATE TABLE dependency_set_file_fp (
                dependency_set_id INTEGER,
                fingerprint_id INTEGER,
                PRIMARY KEY (dependency_set_id, fingerprint_id),
                FOREIGN KEY(dependency_set_id) REFERENCES dependency_set(id) ON DELETE CASCADE,
                FOREIGN KEY(fingerprint_id) REFERENCES file_fp(id)
            ) WITHOUT ROWID;
            CREATE INDEX dependency_set_file_fp_fingerprint_id ON dependency_set_file_fp (fingerprint_id);
            CREATE TABLE test_execution_dependency_set (
                test_execution_id INTEGER PRIMARY KEY,
                dependency_set_id INTEGER,
                FOREIGN KEY(test_execution_id) REFERENCES test_execution(id) ON DELETE CASCADE,
                FOREIGN KEY(dependency_set_id) REFERENCES dependency_set(id)
            );
            CREATE INDEX test_execution_dependency_set_id ON test_execution_dependency_set (dependency_set_id);
            """

    def init_tables(self):
        connection = self.con

        connection.executescript(
            self._create_metadata_statement()
            + self._create_environment_statement()
            + self._create_test_execution_statement()
            + self._create_temp_tables_statement()
            + self._create_file_fp_statement()
            + self._create_test_execution_ffp_statement()
            + self._create_dependency_set_statement()
        )

        connection.execute(f"PRAGMA user_version = {self.version_compatibility()}")

    def fetch_changed_file_data(self, changed_fingerprints, exec_id) -> []:
        in_clause_questionsmarks = ", ".join("?" * len(changed_fingerprints))
        result = []
        for row in self._select_links(
            self.con,
            f"""
            SELECT
                f.filename,
                te.test_name,
                f.method_checksums,
                f.id,
                te.failed,
                te.duration
            FROM test_execution te, {{link_tables}}, file_fp f
            WHERE
                te.{self._test_execution_fk_column()} = ? AND
                {{link_on}} AND
                f.id IN ({in_clause_questionsmarks})
            """,
            [
                exec_id,
            ]
            + list(changed_fingerprints),
        ):
            result.append(
                [
                    row["filename"],
                    row["test_name"],
                    blob_to_checksums(row["method_checksums"]),
                    row["id"],
                    row["failed"],
                    row["duration"],
                ]
            )

        return result

    def fetch_unknown_files(
        self, files_fshas, exec_id
    ) -> []:  # exec_id is environment_id in this module
        with self.con as con:
            con.execute("DELETE FROM changed_files_fshas WHERE exec_id = ?", (exec_id,))
            con.executemany(
                "INSERT INTO changed_files_fshas VALUES (?, ?, ?)",
                [(exec_id, file, fsha) for file, fsha in files_fshas.items()],
            )
            return self._fetch_unknown_files_from_one_v(con, exec_id, exec_id)

    def _fetch_unknown_files_from_one_v(self, con, exec_id, files_shas_id):
        result = {}
        for row in self._select_links(
            con,
            f"""
                SELECT DISTINCT
                    f.filename
                FROM test_execution te, {{link_tables}}, file_fp f
                LEFT OUTER JOIN changed_files_fshas chff
                ON f.filename = chff.filename and f.fsha = chff.fsha AND chff.exec_id = :files_shas_id
                WHERE
                    te.{self._test_execution_fk_column()} = :exec_id AND
                    {{link_on}} AND
                    (f.fsha IS NULL OR chff.fsha IS NULL)
                """,
            {"files_shas_id": files_shas_id, "exec_id": exec_id},
        ):
            result[row["filename"]] = None
        return list(result)

    def delete_filenames(self, con):
        con.execute("DELETE FROM changed_files_mhashes")

    def determine_tests(self, exec_id, files_mhashes):
        with self.con as con:
            if not self._readonly:
                con.execute(
                    f"UPDATE test_execution set forced = NULL WHERE {self._test_execution_fk_column()} = ?",
                    [exec_id],
                )
            self.delete_filenames(con)
            con.executemany(
                "INSERT INTO changed_files_mhashes VALUES (?, ?, ?)",
                [
                    (exec_id, file, checksums_to_blob(mhashes) if mhashes else None)
                    for file, mhashes in files_mhashes.items()
                ],
            )

            # One set per changed file, built once: building it for each test again is
            # quadratic for a file with many tests (issue #292).
            files_checksums = {
                file: frozenset(mhashes)
                for file, mhashes in files_mhashes.items()
                if mhashes
            }
            method_misses = []
            for row in self._select_links(
                self.con,
                f"""
                SELECT
                    f.filename,
                    te.test_name,
                    f.method_checksums,
                    te.failed,
                    te.duration
                FROM test_execution te, {{link_tables}}, file_fp f, changed_files_mhashes chfm
                WHERE
                    chfm.exec_id = ? AND
                    te.{self._test_execution_fk_column()} = ? AND
                    {{link_on}} AND
                    chfm.filename = f.filename
                """,
                [exec_id, exec_id],
            ):
                if not check_fingerprint_db(
                    files_checksums,
                    row["filename"],
                    blob_to_checksums(row["method_checksums"]),
                ):
                    method_misses.append(row["test_name"])

            failing_tests = [
                row["test_name"]
                for row in self.con.execute(
                    f"""
                    SELECT
                        te.test_name
                    FROM test_execution te
                    WHERE
                        te.{self._test_execution_fk_column()} = ? AND
                        te.failed = 1
                    """,
                    [exec_id],
                )
            ]

            return {"affected": method_misses, "failing": failing_tests}

    def delete_test_executions(self, test_names, exec_id):
        with self.con as con:
            for table in self._link_tables():
                con.executemany(
                    f"""
                    DELETE
                    FROM {table}
                    WHERE test_execution_id IN
                        (SELECT id FROM test_execution WHERE {self._test_execution_fk_column()} = ? AND test_name = ?)
                        """,
                    [(exec_id, test_name) for test_name in test_names],
                )
            con.executemany(
                f"""
                DELETE
                FROM test_execution
                WHERE {self._test_execution_fk_column()} = ?
                  AND test_name = ?""",
                [(exec_id, test_name) for test_name in test_names],
            )

    def all_test_executions(self, exec_id):
        return {
            row[0]: {"duration": row[1], "failed": row[2], "forced": row[3]}
            for row in self.con.execute(
                f"""
                SELECT
                    test_name, duration, failed, forced
                FROM test_execution
                WHERE {self._test_execution_fk_column()} = ?
                """,
                (exec_id,),
            )
        }

    def filenames(self, exec_id):
        rows = self._select_links(
            self.con,
            f"""
            SELECT DISTINCT
                f.filename
            FROM
                file_fp f, {{link_tables}}, test_execution te
            WHERE
                {{link_on}} AND
                te.{self._test_execution_fk_column()} = ?
                """,
            (exec_id,),
        )

        return list(dict.fromkeys(row[0] for row in rows))

    # TODO unify with filenames? Restrict not to go into ancient history, but not miss combinations?
    def all_filenames(self):
        cursor = self.con.execute(
            """
            SELECT DISTINCT
                f.filename
            FROM
                file_fp f
                """,
        )

        return [row[0] for row in cursor]

    def filenames_fingerprints(self, exec_id):
        rows = self._select_links(
            self.con,
            f"""
            SELECT DISTINCT
                f.filename,
                f.mtime,
                f.fsha,
                f.id as fingerprint_id,
                sum(failed)
            FROM
                test_execution te, {{link_tables}}, file_fp f
            WHERE
                {{link_on}} AND
                {self._test_execution_fk_column()} = ?
            GROUP BY
                f.filename, f.mtime, f.fsha, f.id
            """,
            (exec_id,),
        )
        fingerprints = {}
        for row in rows:
            if row["fingerprint_id"] in fingerprints:
                fingerprints[row["fingerprint_id"]]["sum(failed)"] += row["sum(failed)"]
            else:
                fingerprints[row["fingerprint_id"]] = dict(row)
        return list(fingerprints.values())

    def fetch_or_create_environment(
        self, environment_name, system_packages, python_version
    ):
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
            "filenames": self.all_filenames(),
            "packages_changed": packages_changed,
            # insert_test_file_fps accepts dependency_sets
            "dependency_sets": True,
        }
