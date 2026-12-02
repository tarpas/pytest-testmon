import pytest

from testmon.db import DB
from testmon.transports import Transport

SET = [
    {"filename": "types.py", "mtime": 1.0, "fsha": "1", "method_checksums": [11]},
    {"filename": "consts.py", "mtime": 1.0, "fsha": "2", "method_checksums": [22]},
]
OWN = {"filename": "test_a.py", "mtime": 1.0, "fsha": "3", "method_checksums": [33]}


def execution(*test_names, dependency_set="digest"):
    return {
        name: {"deps": [OWN], "dependency_set": dependency_set} for name in test_names
    }


def count(db, table):
    return db.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def db(tmp_path):
    with DB(str(tmp_path / ".testmondata")) as database:
        yield database


@pytest.fixture
def exec_id(db):
    return db.initiate_execution("default", "", "3", {})["exec_id"]


def test_set_is_stored_once(db, exec_id):
    db.insert_test_file_fps(execution("t1", "t2"), exec_id, {"digest": SET})
    db.insert_test_file_fps(execution("t3"), exec_id, {"digest": SET})

    assert count(db, "dependency_set") == 1
    assert count(db, "dependency_set_file_fp") == 2
    assert count(db, "test_execution_dependency_set") == 3
    assert count(db, "test_execution_file_fp") == 3
    assert sorted(db.filenames(exec_id)) == ["consts.py", "test_a.py", "types.py"]


def test_change_in_set_member_affects_its_tests(db, exec_id):
    db.insert_test_file_fps(execution("t1", "t2"), exec_id, {"digest": SET})
    db.insert_test_file_fps(execution("t3", dependency_set=None), exec_id)

    assert db.fetch_unknown_files(
        {"types.py": "changed", "consts.py": "2", "test_a.py": "3"}, exec_id
    ) == ["types.py"]
    affected = db.determine_tests(exec_id, {"types.py": [99]})["affected"]
    assert sorted(affected) == ["t1", "t2"]
    assert db.determine_tests(exec_id, {"types.py": [11, 99]})["affected"] == []


def test_unused_set_is_removed(db, exec_id):
    db.insert_test_file_fps(execution("t1", "t2"), exec_id, {"digest": SET})
    db.delete_test_executions(["t1"], exec_id)
    db.finish_execution(exec_id)
    assert count(db, "dependency_set") == 1

    db.insert_test_file_fps(execution("t2", dependency_set=None), exec_id)
    db.finish_execution(exec_id)
    assert count(db, "dependency_set") == 0
    assert count(db, "dependency_set_file_fp") == 0
    assert db.all_filenames() == ["test_a.py"]


def test_storage_without_dependency_sets_gets_plain_dependencies(db, exec_id):
    executions = execution("t1")
    Transport(db, exec_id, stores_dependency_sets=False).insert_test_file_fps(
        executions, {"digest": SET}
    )

    assert executions["t1"]["deps"] == [OWN]
    assert count(db, "dependency_set") == 0
    assert count(db, "test_execution_file_fp") == 3
