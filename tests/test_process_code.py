#  -- coding:utf8 --
import textwrap
from pathlib import Path
from subprocess import run

import pytest

from testmon.process_code import (
    Module,
    read_source_sha,
    match_fingerprint_source,
    covered_blocks,
    create_fingerprint,
    create_fingerprint_source,
    root_fingerprint,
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
    def test_move_statement_across_else(self):
        # The statements stay in the same order, but price(True) changes from 3 to 1.
        before = """\
            def price(flag):
                n = 0
                if flag:
                    n += 1
                    n += 2
                else:
                    n += 4
                return n
        """
        after = """\
            def price(flag):
                n = 0
                if flag:
                    n += 1
                else:
                    n += 2
                    n += 4
                return n
        """
        fingerprint = create_fingerprint_source(before, {2, 3, 4, 5, 8})
        commented = before.replace("n = 0", "n = 0  # init")
        assert match_fingerprint_source(commented, fingerprint)
        assert not match_fingerprint_source(after, fingerprint)

    def test_move_positional_only_boundary(self):
        # add(1, b=2, c=3) is valid only with the original signature.
        before = "def add(a, /, b, c):\n    return a + b + c\n"
        after = "def add(a, b, /, c):\n    return a + b + c\n"
        fingerprint = create_fingerprint_source(before, {2})
        assert not match_fingerprint_source(after, fingerprint)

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


WHOLE = ("names", "module")  # the kinds of the blocks that take the module as a whole


def changed_blocks(before, after, filename=None, whole=False):
    """The names of the blocks of `before` that `after` no longer has. Without `whole`,
    the two blocks that take the module as a whole are left out: `<module>` changes
    with any module-level code."""
    before, after = textwrap.dedent(before), textwrap.dedent(after)
    remaining = set(Module(after, filename=filename).checksums)
    return sorted(
        block.name
        for block in Module(before, filename=filename).blocks
        if block.crc not in remaining and (whole or block.kind not in WHOLE)
    )


def block_names(module):
    """The names of the blocks, without the two that take the module as a whole."""
    return [block.name for block in module.blocks if block.kind not in WHOLE]


def ranges(module):
    """The line ranges of the blocks that have one: those of a name have none."""
    return sorted(
        (block.start, block.end)
        for block in module.blocks
        if block.kind not in ("name", "bound") + WHOLE
    )


def global_block(module):
    return module.blocks[module.around[0]]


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
            # nothing reads the import any more: it may be there for its effect
            ("@functools.lru_cache(maxsize=1)\n", "", ["<global>", "two"]),
            ("b: int", "b: float", ["two"]),
            ("-> int", "-> float", ["two"]),
            ("def two", "async def two", ["two"]),
            ("import functools", "import functools, os", ["<global>"]),
            ("def one", "def uno", ["<name one>", "one"]),
            ("def one", "def added():\n    pass\n\ndef one", []),
            ("def one(a=1):\n    return a\n\n", "", ["<name one>", "one"]),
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
        module = Module(source, filename=filename)
        assert ("def " in global_block(module).code) == stays
        assert "def inner" not in "".join(block.code for block in module.blocks)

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
        assert [block.name for block in module.blocks] == [
            "A.run",
            "B.run",
            "<names>",
            "<global>",
            "<decorators>",
            "<module>",
        ]
        assert len({block.crc for block in module.blocks}) == 6

    def test_same_function_twice(self):
        source = """\
            if True:
                def run():
                    return 1
            else:
                def run():
                    return 1
            """
        assert len({block.crc for block in Module(source).blocks}) == 6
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
        assert ranges(module) == [
            (1, 6),  # the global block
            (1, 6),  # the decorator block
            (2, 3),
            (6, 6),
        ]

    def test_decorator_line_gives_no_function(self):
        source = """\
            @decorator
            def one():
                return 1
            """
        module = Module(source)
        assert [module.blocks[index].name for index in covered_blocks(module, {1})] == [
            "<global>",
            "<decorators>",
            "<module>",
        ]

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
        assert bool({"<global>", "<decorators>"} & set(changed)) == stays

    def test_fixture_decorators_are_in_the_decorator_block(self):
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
        assert changed == ["<decorators>", "value"]

    def test_file_checksum_changes_with_an_added_function(self):
        source = "def test_one():\n    pass\n"
        module = Module(source)
        assert module.checksums[-1] == module.file_checksum
        assert (
            module.file_checksum
            not in Module(source + "\ndef test_two():\n    pass\n").checksums
        )
        assert module.file_checksum in Module(source + "\n# a comment\n").checksums


class TestNameBlocks:
    """A module-level statement that only binds a name is a block of that name."""

    SOURCE = """\
        import os
        from lib import helper, LIMIT as L
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from lib import Kind

        BASE = 5
        DOUBLE = BASE * 2
        first, second = 1, 2
        total: int = 0
        total += 1

        def one(kind: Kind):
            return helper(DOUBLE) + L + first + total + len(os.sep)

        def two():
            return second
    """

    @pytest.mark.parametrize(
        "old, new, changed",
        [
            ("BASE = 5", "BASE = 6", ["<name BASE>"]),
            ("BASE * 2", "BASE * 3", ["<name DOUBLE>"]),
            ("LIMIT as L", "OTHER as L", ["<name L>"]),
            ("helper, ", "", ["<bound helper>", "<name helper>", "one"]),
            # renamed: nothing reads the new name, so the global block has the import
            (
                "LIMIT as L",
                "LIMIT as M",
                ["<bound L>", "<global>", "<name L>", "one"],
            ),
            ("from lib import Kind", "from other import Kind", ["<name Kind>"]),
            # No longer under TYPE_CHECKING: the name exists when the code runs. And
            # nothing reads TYPE_CHECKING any more.
            (
                "if TYPE_CHECKING:\n    from lib import Kind",
                "from lib import Kind",
                ["<global>", "<name Kind>"],
            ),
            ("1, 2", "1, 3", ["<name first>", "<name second>"]),
            ("total += 1", "total += 2", ["<name total>"]),
            ("total += 1", "", ["<name total>"]),
            ("BASE = 5", "BASE = 5\nADDED = 1", []),
            ("BASE = 5", "BASE = 5\nimport sys", ["<global>"]),  # for its effect?
            ("BASE = 5", "BASE = 5\nBASE = 6", ["<name BASE>"]),
            ("def two", "def renamed", ["<name two>", "two"]),
            # a name that one() reads starts to exist
            ("BASE = 5", "BASE = 5\nlen = None", ["one"]),
        ],
    )
    def test_what_a_change_touches(self, old, new, changed):
        source = textwrap.dedent(self.SOURCE)
        assert old in source
        assert changed_blocks(source, source.replace(old, new)) == changed

    def test_name_blocks_have_no_lines(self):
        module = Module(self.SOURCE)
        assert [module.blocks[i].kind for i in covered_blocks(module, {8, 9})] == [
            "global",
            "decorators",
            "module",
        ]

    def test_import_needs_its_name_to_be_there(self):
        """An import runs with the global code. What it names has to be there, also
        when the tests of the module never read it: `<bound name>` says only that."""
        source = """\
            import effect
            from lib import unused, used
            LIMIT = 1

            def one():
                return unused

            used()
        """
        module = Module(source)
        blocks = {block.name: block for block in module.blocks}
        assert global_block(module).reads.needs == [("lib", 0, "unused")]
        assert blocks["<bound unused>"].reads.needs == [("lib", 0, "unused")]
        assert blocks["<bound LIMIT>"].reads.needs == []
        # `def one` is all its name block holds, and the global block holds `used`
        assert "<bound one>" not in blocks and "<bound used>" not in blocks
        assert changed_blocks(source, source.replace("= 1", "= 2")) == ["<name LIMIT>"]
        assert create_fingerprint(module, {6}) == [
            blocks[name].crc for name in ("one", "<global>", "<decorators>", "<module>")
        ]

    def test_statement_that_binds_two_names_is_in_both_blocks(self):
        codes = {block.name: block.code for block in Module("a = b = 1\n").blocks}
        assert codes["<name a>"].split("=", 1)[1] == codes["<name b>"].split("=", 1)[1]

    def test_reads(self):
        module = Module(self.SOURCE)
        reads = {block.name: block.reads for block in module.blocks if block.reads}
        assert reads["one"].names == {
            "Kind",
            "helper",
            "DOUBLE",
            "L",
            "first",
            "total",
            "os",
        }
        assert reads["one"].attributes == {("os", "sep")}
        assert reads["<name DOUBLE>"].names == {"BASE", "DOUBLE"}
        assert reads["<name helper>"].imports == [("helper", "lib", 0, "helper")]
        assert module.bound >= {"os", "L", "Kind", "BASE", "one", "two"}

    def test_nested_function_reads_for_the_one_around_it(self):
        source = """\
            LIMIT = 1

            def outer():
                def inner():
                    return LIMIT
                return inner
            """
        outer, inner = (block.reads.names for block in Module(source).blocks[:2])
        assert outer == inner == {"LIMIT"}

    def test_parameter_is_a_read(self):
        """A test requests a fixture by the name of a parameter."""
        source = "from fixtures import client\n\ndef test_one(client):\n    pass\n"
        module = Module(source)
        assert "<name client>" in [block.name for block in module.blocks]
        assert module.blocks[0].reads.names == {"client"}


class TestGlobalBlock:
    """The module-level code that is not a name statement, and the names it reads."""

    @pytest.mark.parametrize(
        "source",
        [
            "class A:\n    limit = 1\n",
            "print(1)\n",
            "if debug:\n    LIMIT = 1\n",
            "for item in (1, 2):\n    pass\n",
            "from lib import *\n",
            "from __future__ import annotations\n",
            "__all__ = ['a']\n",
            "config.limit = 1\n",
            "config['limit'] = 1\n",
            "LIMIT: int\n",  # binds nothing when the code runs
            "import effect\n",  # nothing reads it
            "if TYPE_CHECKING:\n    import lib\nelse:\n    lib = None\n",
            # pytest reads these by their name, or collects them
            "pytestmark = 1\n",
            "pytest_plugins = ['a']\n",
            "TestMachine = Machine.TestCase\n",
            "test_alias = make_test()\n",
        ],
    )
    def test_statement_is_global(self, source):
        assert changed_blocks("", source) == ["<global>"]

    @pytest.mark.parametrize(
        "source",
        [
            "LIMIT = 1\n",
            "test_cases = [(1, 2), (3, 4)]\n",  # no test: a list
            "def helper():\n    pass\n",
            "if TYPE_CHECKING:\n    import lib\n",
        ],
    )
    def test_statement_is_not_global(self, source):
        assert changed_blocks("", source) == []

    def test_name_that_global_code_reads(self):
        source = """\
            BASE = 1
            LIMIT = BASE + 1
            OTHER = 3

            class Config:
                limit = LIMIT
            """
        names = block_names(Module(source))
        assert names == ["<name OTHER>", "<bound OTHER>", "<global>", "<decorators>"]
        assert changed_blocks(source, source.replace("BASE = 1", "BASE = 2")) == [
            "<global>"
        ]

    def test_order_of_a_held_name_and_the_code_that_reads_it(self):
        source = "LIMIT = 1\nregister(LIMIT)\nLIMIT = 2\n"
        swapped = "LIMIT = 1\nLIMIT = 2\nregister(LIMIT)\n"
        assert changed_blocks(source, swapped) == ["<global>"]

    def test_class_attribute_binds_no_module_level_name(self):
        source = "name = 1\n\nclass A:\n    name = 2\n"
        assert "<name name>" in [block.name for block in Module(source).blocks]

    @pytest.mark.parametrize(
        "filename, whole",
        [
            ("conftest.py", True),
            ("app/urls.py", True),
            ("app/settings.py", True),
            ("app/test_settings.py", True),
            ("app/settings/base.py", True),
            ("app/models.py", False),
        ],
    )
    def test_module_read_by_name_has_no_name_blocks(self, filename, whole):
        source = "LIMIT = 1\n\ndef view():\n    pass\n"
        changed = changed_blocks(source, source.replace("= 1", "= 2"), filename)
        assert changed == (["<global>"] if whole else ["<name LIMIT>"])
        removed = changed_blocks(source, "LIMIT = 1\n", filename)
        assert ("<global>" in removed) == whole

    def test_function_under_if_keeps_its_name(self):
        """It has no name block, so the global block tells that the name is bound."""
        source = "if fast:\n    def run():\n        pass\n"
        module = Module(source)
        assert "def run" in global_block(module).code
        assert block_names(module) == ["run", "<global>", "<decorators>"]

    def test_file_without_statements(self):
        for source in ("", "# a comment\n"):
            module = Module(source)
            assert [block.name for block in module.blocks] == [
                "<names>",
                "<global>",
                "<decorators>",
                "<module>",
            ]
            assert global_block(module).code == ""
            assert len({block.crc for block in module.blocks}) == 4
        assert changed_blocks("", "# a comment\n") == []

    def test_syntax_error_has_no_blocks(self):
        assert Module("def (:\n").blocks == []
        assert root_fingerprint(Module("def (:\n")) == []


class TestWholeModuleBlocks:
    """Two blocks take the module as a whole. `<names>` lists the names it binds, for
    the code that reads a name through a star import of it. `<module>` is all its
    module-level code, for the tests that executed a line in the file."""

    SOURCE = """\
        import os
        LIMIT = 1
        VALUE = LIMIT
        LIMIT = 2
        _private = 3

        def one():
            return VALUE

        class Config:
            pass
    """

    @pytest.mark.parametrize(
        "old, new, changed",
        [
            # the order of two assignments is in no other block
            ("VALUE = LIMIT\nLIMIT = 2", "LIMIT = 2\nVALUE = LIMIT", ["<module>"]),
            ("LIMIT = 2", "LIMIT = 3", ["<module>", "<name LIMIT>"]),
            ("import os", "import os, sys", ["<global>", "<module>", "<names>"]),
            ("pass", "limit = 1", ["<global>", "<module>"]),
            # a function is not module-level code, and neither is its name
            ("return VALUE", "return VALUE + 1", ["one"]),
            ("def one", "def added():\n    pass\n\ndef one", ["<names>"]),
            # a star import does not give a private name
            ("_private = 3", "_private = 3\n_other = 4", ["<module>"]),
        ],
    )
    def test_what_a_change_touches(self, old, new, changed):
        source = textwrap.dedent(self.SOURCE)
        assert old in source
        after = source.replace(old, new)
        assert changed_blocks(source, after, whole=True) == changed

    def test_all_decides_what_a_star_import_gives(self):
        source = "__all__ = ['one']\none = 1\n_two = 2\n"
        exported = source.replace("['one']", "['one', '_two']")
        assert "<names>" in changed_blocks(source, exported, whole=True)
        assert "<names>" in changed_blocks(source, source + "_three = 3\n", whole=True)

    def test_module_block_is_for_the_tests_that_executed_the_file(self):
        """A module that is only imported gives the global and the decorator block."""
        module = Module(self.SOURCE)
        assert [module.blocks[i].kind for i in covered_blocks(module, {1})] == [
            "global",
            "decorators",
            "module",
        ]
        assert [module.blocks[i].kind for i in module.around] == [
            "global",
            "decorators",
        ]
        assert covered_blocks(module, set()) == ()

    def test_annotation_without_value_binds_nothing(self):
        """The import of the name fails, so its bound block has to go."""
        assert changed_blocks("LIMIT = 1\n", "LIMIT: int\n") == [
            "<bound LIMIT>",
            "<global>",
            "<name LIMIT>",
        ]
        assert "<bound LIMIT>" in block_names(Module("LIMIT: int = 1\n"))


class TestDecoratorBlock:
    """The decorators that may register a function, for the tests that never run it."""

    SOURCE = """\
        import functools
        import pytest
        from app import app

        @app.route("/one")
        def one():
            return 1

        @functools.wraps(one)
        @pytest.mark.skip
        def two():
            return 2

        class Views:
            @property
            def three(self):
                return 3
    """

    @pytest.mark.parametrize(
        "old, new, changed",
        [
            ('"/one"', '"/uno"', ["<decorators>", "one"]),
            ('@app.route("/one")\n', "", ["<decorators>", "one"]),
            ("def one", "def uno", ["<decorators>", "<name one>", "one", "two"]),
            ("return 1", "return 11", ["one"]),
            # held to be harmless: they act when the function is called
            ("@functools.wraps(one)\n", "", ["<global>", "two"]),
            ("@pytest.mark.skip\n", "", ["<global>", "two"]),
            ("    @property\n", "", ["Views.three"]),
            (
                "@property",
                "@app.route('/three')",
                ["<decorators>", "Views.three"],
            ),
            (
                "class Views",
                "@app.route('/new')\ndef new():\n    pass\n\nclass Views",
                ["<decorators>"],
            ),
        ],
    )
    def test_what_a_change_touches(self, old, new, changed):
        source = textwrap.dedent(self.SOURCE)
        assert old in source
        assert changed_blocks(source, source.replace(old, new)) == changed

    def test_first_registering_decorator_changes_the_block(self):
        source = "def one():\n    pass\n"
        assert changed_blocks(source, "@register\n" + source) == ["<decorators>", "one"]

    def test_name_that_a_decorator_reads_is_global(self):
        names = [block.name for block in Module(self.SOURCE).blocks]
        assert "<name app>" not in names
        assert "<name functools>" in names


class TestCodeToBlocks:
    def test_simple_function(self):
        m = Module(
            """\
                def add(a, b):
                    return a + b

                assert add(1, 2) == 3"""
        )
        assert ranges(m) == [(1, 4), (1, 4), (2, 3)]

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
        assert ranges(m) == [(1, 7), (1, 7), (2, 3), (5, 6)]

    def test_class_with_one_method(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a + b
            """
        )
        assert ranges(m) == [(1, 3), (1, 3), (3, 3)]

    def test_class_with_one_method_modified(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a - b"""
        )
        assert ranges(m) == [(1, 3), (1, 3), (3, 3)]

    def test_class_with_two_methods(self):
        m = Module(
            """\
            class A(object):
                def add(self, a, b):
                    return a + b
                def subtract(self, a, b):
                    return a - b"""
        )
        assert ranges(m) == [(1, 5), (1, 5), (3, 3), (5, 5)]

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
        assert ranges(m) == [(1, 5), (1, 5), (3, 3), (5, 5)]

    def test_class_with_renamed_method(self):
        m = Module(
            """\
                class A(object):
                    def add1(self, a, b):
                        return a + b
                    def subtract(self, a, b):
                        return a - b"""
        )
        assert ranges(m) == [(1, 5), (1, 5), (3, 3), (5, 5)]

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
        assert ranges(m) == [(1, 9), (1, 9), (3, 9), (6, 6), (9, 9)]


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
