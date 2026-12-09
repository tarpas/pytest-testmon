#  -- coding:utf8 --
import textwrap
from pathlib import Path
from subprocess import run

import pytest

from testmon.process_code import (
    Module,
    read_source_sha,
    match_fingerprint_source,
    create_fingerprint_source,
    get_source_sha,
    noncached_get_files_shas,
)
from testmon.testmon_core import SourceTree

try:
    from StringIO import StringIO as MemFile
except ImportError:
    from io import BytesIO as MemFile  # noqa: F401

pytest_plugins = ("pytester",)


def git(*args):
    """Run git in the current directory and fail loudly if it fails."""
    return run(["git", *args], check=True, capture_output=True)


def git_init():
    """A repo with an identity, so commits work on machines without a global git config."""
    git("init", "-b", "main")
    git("config", "user.name", "testmon tests")
    git("config", "user.email", "tests@testmon.org")


class TestCreateAndMatchFingerprintRoundtrip:
    def test_minimal_module(self):
        fingerprint = create_fingerprint_source(
            """\
            print("a") # <
            """,
            {1},  # covered line numbers, also marked in the source.
        )
        assert (
            # this is used for deselection (before execution)
            # if fingerprint doesn't match test must be re-executed
            # otherwise next source file is checked against it's
            # fingerprint
            match_fingerprint_source(
                """\
                                                print("changed")
                                                """,
                fingerprint,
            )
            is False
        )

    def test_nonexecuted(self):
        fingerprint = create_fingerprint_source(
            """\
            print("a") # !
            """,
            {},  # module not executed at all
        )
        assert match_fingerprint_source(
            """\
            print("anything_should_match")
            """,
            fingerprint,
        )

    def test_module_level_change(self):
        fingerprint = create_fingerprint_source(
            """\
            print("a")    # <
            def test_1(): # <
                print(1)  # <
            """,
            {1, 2, 3},  # covered line numbers, also marked in the source.
        )
        assert (
            match_fingerprint_source(
                """\
                                                    print("changed")
                                                    def test_1():
                                                        print(1)
                                                    """,
                fingerprint,
            )
            is False
        )

    def test_method_change_unexecuted1(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # !
            def test_2(): # <
                print(2)  # <
            """,
            {1, 3, 4},  # covered line numbers, also marked in the source.
        )
        assert match_fingerprint_source(
            """\
            def test_1():
                whatever
            def test_2():
                print(2)
            """,
            fingerprint,
        )

    def test_method_change_unexecuted2(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # <
            def test_2(): # <
                print(2)  # !
            """,
            {1, 2, 3},  # covered line numbers, also marked in the source
        )
        assert match_fingerprint_source(
            """\
            def test_1():
                print(1)
            def test_2():
                whatever
            """,
            fingerprint,
        )

    def test_method_name_executed(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # <
            def test_2(): # <
                print(2)  # !
            """,
            {1, 2, 3},  # covered line numbers, also marked in the source
        )
        assert (
            match_fingerprint_source(
                """\
                                                    def test_changed():
                                                        print(1)
                                                    def test_2():
                                                        print(2)
                                                    """,
                fingerprint,
            )
            is False
        )

    def test_method_body_executed(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # <
            def test_2(): # <
                print(2)  # !
            """,
            {1, 2, 3},  # covered line numbers, also marked in the source
        )
        assert (
            match_fingerprint_source(
                """\
                                                    def test_1():
                                                        print("changed")
                                                    def test_2():
                                                        print(2)
                                                    """,
                fingerprint,
            )
            is False
        )

    def test_module_level_change2(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # !
            def test_2(): # <
                print(2)  # !
            """,
            {1, 3},  # covered line numbers, also marked in the source
        )
        assert match_fingerprint_source(
            """\
                def test_1():
                    print("changed")
                def test_2():
                    print("changed")
                """,
            fingerprint,
        )

    def test_method_name_unexecuted(self):
        fingerprint = create_fingerprint_source(
            """\
            def test_1(): # <
                print(1)  # <
            def test_2(): # <
                print(2)  # !
            """,
            {1, 2, 3},
        )
        assert match_fingerprint_source(
            """\
            def test_1():
                print(1)
            def test_changed():
                print(2)
            """,
            fingerprint,
        )

    def test_doctest_same(self):
        fingerprint = create_fingerprint_source(
            """\
                >>> 1
                1
            """,
            {1},
            ext="txt",
        )
        assert match_fingerprint_source(
            """\
                >>> 1
                1
            """,
            fingerprint,
            ext="txt",
        )

    def test_doctest_different(self):
        fingerprint = create_fingerprint_source(
            """\
                >>> 1
                1
            """,
            {1},
            ext="txt",
        )
        assert not match_fingerprint_source(
            """\
                >>> 2
                2
            """,
            fingerprint,
            ext="txt",
        )


SAMPLESDIR = Path(__file__).parent / "samples"


class TestReadSrc:
    def test_read_file_with_fsha(self, testdir):
        content = '# -*- coding: cp1250 -*-\n\nprint("š")\n'
        test_file = Path(testdir.tmpdir) / "print1250r.py"
        test_file.write_bytes(content.encode("cp1250"))

        source, _ = read_source_sha(test_file)
        assert "š" in source

    def test_read_file_with_fsha_1250(self, testdir):
        content = '# -*- coding: cp1250 -*-\n\nprint("š")\n'
        test_file = Path(testdir.tmpdir) / "print1250r.py"
        test_file.write_bytes(content.encode("cp1250"))

        _, fsha = read_source_sha(test_file)
        assert fsha == "e352deab2c4ee837f17e62ce1eadfeb898e76747"

    def test_read_empty_file_with_fsha(self):
        assert read_source_sha(SAMPLESDIR / "empty.py") == (
            "",
            "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
        )

    def test_read_nonexistent_file_with_fsha(self):
        assert read_source_sha(SAMPLESDIR / "notexist.py") == (
            None,
            None,
        )

    def test_read_file_with_fsha_no_newline_eof(self):
        _, fsha = read_source_sha(SAMPLESDIR / "no_newline_eof.py")
        assert fsha == "2ec482d52166df7d06bbb35c9f609520b370e498"

    def test_read_file_with_CR_NL(self, testdir):
        # Create a file with CR+CR+NL line endings (as in the original sample file)
        content = "def fction():\r\r\n    return 0\r\r\n\r\r\n\r\r\n# eof\r\r\n"
        test_file = Path(testdir.tmpdir) / "slash_r_n_file.py"
        test_file.write_bytes(content.encode("utf-8"))

        _, fsha = read_source_sha(test_file)
        assert fsha == "fdc00c4cb4c9620aa04f768706aab7fc29f68883"

    @pytest.mark.parametrize("ext", [".py", ".p y"])
    def test_sha_git_file(self, testdir, ext):
        testdir.makefile(
            ext=ext,
            file="""
            pass

        """,
        )
        git_init()
        git("add", f"file{ext}")

        source, fsha = get_source_sha(testdir.tmpdir.strpath, f"file{ext}")
        assert fsha == "fc80254b619d488138a43632b617124a3d324702"
        assert source is None

    def test_sha_git_file_commit(self, testdir):
        testdir.makepyfile(
            filename="""
            pass

        """
        )
        git_init()
        git("add", "filename.py")
        git("commit", "-m", "Reasonable commit message")
        source, fsha = get_source_sha(testdir.tmpdir.strpath, "filename.py")
        assert fsha == "fc80254b619d488138a43632b617124a3d324702"
        assert source is None

    def test_sha_git_change(self, testdir):
        testdir.makepyfile(filename=" ")
        git_init()
        git("add", "filename.py")
        testdir.makepyfile(
            filename="""
            pass

        """
        )

        source, fsha = get_source_sha(testdir.tmpdir.strpath, "filename.py")
        assert fsha == "fc80254b619d488138a43632b617124a3d324702"
        assert source is not None

    @pytest.mark.parametrize(
        "content",
        [
            b"# multi-byte utf-8: P\xc5\x99\xc3\xadli\xc5\xa1\ndef f():\n    return 1\n",
            b"def f():\n\f    return 1\n",
            b"def f():\r\n    return 1\r\n",
        ],
        ids=["utf8", "formfeed", "crlf"],
    )
    def test_fsha_matches_git_index(self, testdir, content):
        # The computed fsha must equal what `git ls-files --stage` reports, otherwise
        # a file looks changed whenever it flips between modified and unmodified.
        test_file = Path(testdir.tmpdir) / "file.py"
        test_file.write_bytes(content)
        git_init()
        git("config", "core.autocrlf", "true")
        git("add", "file.py")
        index_sha = git("ls-files", "--stage", "file.py").stdout.split()[1].decode()

        _, fsha = read_source_sha(test_file)
        assert fsha == index_sha

    def test_sha_git_file_from_subdirectory(self, testdir):
        testdir.mkpydir("pkg")
        testdir.makepyfile(**{"pkg/inner": "pass\n"})
        git_init()
        git("add", ".")

        index_sha = (
            git("ls-files", "--stage", "pkg/inner.py").stdout.split()[1].decode()
        )

        rootdir = testdir.tmpdir.strpath
        with testdir.tmpdir.join("pkg").as_cwd():
            source, fsha = get_source_sha(rootdir, "pkg/inner.py")
        assert source is None
        assert fsha == index_sha

    def test_sha_non_git_file(self, testdir):
        # This file will not be recognized as git file because it's not in a git repo
        # sha will be calculated manually
        content = '# -*- coding: cp1250 -*-\n\nprint("š")\n'
        test_file = Path(testdir.tmpdir) / "print1250r.py"
        test_file.write_bytes(content.encode("cp1250"))

        source, fsha = get_source_sha(testdir.tmpdir.strpath, "print1250r.py")
        assert fsha == "e352deab2c4ee837f17e62ce1eadfeb898e76747"
        assert source is not None


def changed_blocks(before, after):
    """The names of the blocks of `before` that `after` no longer has."""
    remaining = set(Module(after).checksums)
    return sorted(
        block.name for block in Module(before).blocks if block.crc not in remaining
    )


class TestFunctionBlocks:
    """A function's block is its decorators, signature and body; the code around keeps
    nothing of it, or its name where the name alone has an effect."""

    SOURCE = """\
        import functools

        def one(a=1):
            return a

        @functools.lru_cache(maxsize=1)
        def two(b: int) -> int:
            return b
    """

    @pytest.mark.parametrize(
        "old, new, changed",
        [
            ("a=1", "a=2", ["one"]),
            ("return a", "return a + 1", ["one"]),
            ("maxsize=1", "maxsize=2", ["two"]),
            ("@functools.lru_cache(maxsize=1)\n", "", ["two"]),
            ("b: int", "b: float", ["two"]),
            ("-> int", "-> float", ["two"]),
            ("def two", "async def two", ["two"]),
            ("import functools", "import functools, os", ["<module>"]),
            ("def one", "def uno", ["one"]),
            ("def one", "def added():\n    pass\n\ndef one", []),
            ("def one(a=1):\n    return a\n\n", "", ["one"]),
        ],
    )
    def test_what_a_change_touches(self, old, new, changed):
        source = textwrap.dedent(self.SOURCE)
        assert old in source
        assert changed_blocks(source, source.replace(old, new)) == changed

    @pytest.mark.parametrize(
        "source, filename, stays",
        [
            ("def one():\n    pass\n", "lib.py", False),
            ("def pytest_runtest_setup():\n    pass\n", "tests/conftest.py", True),
            ("class A:\n    def one(self):\n        pass\n", "lib.py", True),
            ("class TestA:\n    def test_one(self):\n        pass\n", "t.py", False),
            ("class TestA(B):\n    def test_one(self):\n        pass\n", "t.py", True),
            (
                "class A(metaclass=M):\n    def one(self):\n        pass\n",
                "lib.py",
                True,
            ),
            ("class A:\n    def __eq__(self, other):\n        pass\n", "lib.py", True),
            ("def __getattr__(name):\n    pass\n", "lib.py", True),
            (
                "class A(B):\n    def one(self):\n        def inner():\n"
                "            pass\n        return inner\n",
                "lib.py",
                True,
            ),
        ],
    )
    def test_where_the_name_stays(self, source, filename, stays):
        """A method, unless of a test class without bases; a special method; a hook or
        a fixture of a conftest.py."""
        *functions, around = Module(source, filename=filename).blocks
        assert ("def " in around.code) == stays
        assert "def inner" not in "".join(block.code for block in [*functions, around])

    def test_same_function_in_two_classes(self):
        module = Module(
            """\
            class A:
                def run(self):
                    pass

            class B:
                def run(self):
                    pass
            """
        )
        assert [block.name for block in module.blocks] == ["A.run", "B.run", "<module>"]
        assert len({block.crc for block in module.blocks}) == 3

    def test_same_function_twice(self):
        source = """\
            if True:
                def run():
                    return 1
            else:
                def run():
                    return 1
            """
        assert len({block.crc for block in Module(source).blocks}) == 3
        fingerprint = create_fingerprint_source(source, {1, 2, 3})
        changed_first = source.replace("return 1", "return 2", 1)
        assert not match_fingerprint_source(changed_first, fingerprint)

    def test_nested_function_is_its_own_block(self):
        source = """\
            def outer():
                def inner(a=1):
                    return a
                return inner
            """
        assert changed_blocks(source, source.replace("a=1", "a=2")) == ["outer.inner"]

    def test_decorator_line_is_outside_of_the_function_above(self):
        module = Module(
            """\
            def one():
                return 1

            @decorator
            def two():
                return 2
            """
        )
        assert sorted((block.start, block.end) for block in module.blocks) == [
            (1, 6),
            (2, 3),
            (6, 6),
        ]

    def test_decorated_first_statement_is_in_the_module_block(self):
        fingerprint = create_fingerprint_source(
            """\
            @decorator
            def one():
                return 1
            """,
            {1},
        )
        assert len(fingerprint) == 1

    @pytest.mark.parametrize(
        "added, stays",
        [
            ("def helper():\n    pass\n", False),
            ("def setup_function():\n    pass\n", True),
            ("def setUpModule():\n    pass\n", True),
            ("def pytest_generate_tests(metafunc):\n    pass\n", True),
            ("@pytest.fixture\ndef value():\n    return 1\n", True),
            ("@fixture(scope='module')\ndef value():\n    return 1\n", True),
        ],
    )
    def test_name_stays_where_pytest_looks_it_up(self, added, stays):
        source = "import pytest\n\ndef test_one():\n    pass\n"
        changed = changed_blocks(source, source + "\n" + added)
        assert ("<module>" in changed) == stays

    def test_fixture_keeps_its_decorators_around_it(self):
        source = textwrap.dedent(
            """\
            import pytest

            @pytest.fixture
            def value():
                return 1
            """
        )
        changed = changed_blocks(
            source, source.replace("@pytest.fixture", "@pytest.fixture(autouse=True)")
        )
        assert changed == ["<module>", "value"]

    def test_file_checksum_changes_with_an_added_function(self):
        source = "def test_one():\n    pass\n"
        module = Module(source)
        assert module.checksums[-1] == module.file_checksum
        assert (
            module.file_checksum
            not in Module(source + "\ndef test_two():\n    pass\n").checksums
        )
        assert module.file_checksum in Module(source + "\n# a comment\n").checksums


class TestCodeToBlocks:
    def test_simple_function(self):
        m = Module(
            """\
                def add(a, b):
                    return a + b

                assert add(1, 2) == 3"""
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 4),
            (2, 3),
        ]

    def test_two_functions(self):
        m = Module(
            """\
                def add(a, b):
                    return a + b

                def subtract(a, b):
                    return a - b

                assert add(1, 2) == 3
            """
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 7),
            (2, 3),
            (5, 6),
        ]

    def test_class_with_one_method(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a + b
            """
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 3),
            (3, 3),
        ]

    def test_class_with_one_method_modified(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a - b"""
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 3),
            (3, 3),
        ]

    def test_class_with_two_methods(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a + b
                def subtract(self, a, b):
                    return a - b"""
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 5),
            (3, 3),
            (5, 5),
        ]

    def test_class_with_two_methods_one_modified(self):
        m = Module(
            """\
                class A(object):
                    def add(self, a, b):
                        return a + b
                    def subtract(self, a, b):
                        return a - b - 1
                        """
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 5),
            (3, 3),
            (5, 5),
        ]

    def test_class_with_renamed_method(self):
        m = Module(
            """\
                class A(object):
                    def add1(self, a, b):
                        return a + b
                    def subtract(self, a, b):
                        return a - b"""
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (1, 5),
            (3, 3),
            (5, 5),
        ]

    def test_match_case(self):
        m = Module(
            """
            def f(a):
                match a:
                    case 23:
                        def b():
                            print("23")
                    case 46:
                        def b():
                            print("46")
            """
        )
        assert sorted([(b.start, b.end) for b in m.blocks]) == [
            (2, 9),
            (3, 9),
            (6, 6),
            (9, 9),
        ]


class TestModule:
    def test_read_source(self, testdir):
        testdir.makepyfile(
            a="""
            pass

        """
        )
        git_init()
        git("add", "a.py")
        git("commit", "-m", "Reasonable commit message")
        module = SourceTree("").get_file("a.py")
        assert "pass" in module.source_code


def test_noncached_get_files_shas(testdir):
    git_init()
    testdir.makepyfile(test_file="def test(): pass")
    git("add", ".")
    git("commit", "-m", "Initial commit")

    assert isinstance(noncached_get_files_shas(testdir.tmpdir.strpath), dict)
