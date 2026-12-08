import ast
import os
import textwrap
import zlib
from functools import lru_cache
import sqlite3
import hashlib
from pathlib import Path
from typing import Optional, Union
from array import array
from subprocess import run, CalledProcessError

from coverage.phystokens import source_encoding

CHECKUMS_ARRAY_TYPE = "i"


def to_signed(unsigned33):
    unsigned33 = unsigned33 & 0xFFFFFFFF
    return (unsigned33 ^ 0x80000000) - 0x80000000


def debug_encode_lines(lines):
    return lines


def debug_code_to_blob(checksums):
    return ";\n".join(checksums)


def debug_blob_to_code(blob):
    return blob.split(";\n")


def methods_to_checksums(blocks) -> [int]:
    checksums = []
    for block in blocks:
        checksums.append(to_signed(zlib.crc32(block.encode("UTF-8"))))

    return checksums


def checksums_to_blob(checksums: [int]) -> sqlite3.Binary:
    blob = array(CHECKUMS_ARRAY_TYPE, checksums)
    data = blob.tobytes()
    return sqlite3.Binary(data)


def blob_to_checksums(blob):
    arr = array(CHECKUMS_ARRAY_TYPE)
    arr.frombytes(blob)
    return arr.tolist()


GAP_MARKS = {i: f"{i}GAP" for i in range(-1, 64)}
INVERTED_GAP_MARKS_CHECKSUMS = {
    methods_to_checksums([f"{i}GAP"])[0]: i for i in range(-1, 64)
}


class Block:
    def __init__(self, start, end, code=0, name=""):
        # assert start <= end
        self.start = start
        self.end = end
        self.name = name
        self.code = code
        self._crc = None

    @property
    def checksum(self):
        return self.code

    @property
    def crc(self):
        """Computed once: the module-level block of a big file is long and in every fingerprint."""
        if self._crc is None:
            self._crc = methods_to_checksums([self.code])[0]
        return self._crc

    def __repr__(self):
        return f"{self.start}-{self.end} h: {self.checksum}, n:{self.name}, repr:{self.code}"

    def __eq__(self, other):
        return (self.start, self.end, self.checksum, self.name) == (
            other.start,
            other.end,
            other.checksum,
            other.name,
        )

    def __ne__(self, other):
        return not self.__eq__(other)


@lru_cache(300)
def bytes_to_string_and_fsha(byte_stream: bytes) -> Union[str, bytes]:
    # The fsha must equal git's blob sha of the CRLF-normalized bytes, so that it
    # matches the index entry returned by get_files_shas() and no read is needed
    # for files git reports as unmodified. The header length is the byte length,
    # and hashing happens before the \f replacement (git does not touch \f).
    byte_stream = byte_stream.replace(b"\r\n", b"\n")
    hsh = hashlib.sha1()
    hsh.update(b"blob %u\0" % len(byte_stream))
    hsh.update(byte_stream)
    # Replace \f because of http://bugs.python.org/issue19035
    byte_stream = byte_stream.replace(b"\f", b" ")
    byte_string = byte_stream.decode(source_encoding(byte_stream), "replace")
    if byte_string and byte_string[-1] != "\n":
        byte_string += "\n"
    return byte_string, hsh.hexdigest()


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _first_lineno(node):
    """Where a statement starts: at its first decorator, if it has any."""
    decorators = getattr(node, "decorator_list", None)
    return decorators[0].lineno if decorators else node.lineno


def _next_lineno(nodes, i, end):
    try:
        return _first_lineno(nodes[i + 1]) - 1
    except IndexError:
        return end
    except AttributeError:
        return None


def import_records(node, module_scope=True):
    """Yield (module, level, imported name, exported name) in source order.

    All imports count as dependencies. Only module-scope from-imports bind
    names that can be imported from this module, including inside an if or try.
    """
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name, 0, None, None
    elif isinstance(node, ast.ImportFrom):
        for alias in node.names:
            exported = (alias.asname or alias.name) if module_scope else None
            yield node.module or "", node.level, alias.name, exported
    else:
        module_scope = module_scope and not isinstance(node, (ast.ClassDef, *FUNCTIONS))
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.expr):
                yield from import_records(child, module_scope)


# Functions that pytest finds in a module or class by their name: adding one changes what
# the tests next to it do, although none of them executed it before.
PYTEST_NAMES = frozenset(
    {
        "setup_module",
        "teardown_module",
        "setup_function",
        "teardown_function",
        "setup_class",
        "teardown_class",
        "setup_method",
        "teardown_method",
        "setUpModule",
        "tearDownModule",
    }
)


def _is_fixture(node):
    """Decorated with pytest.fixture, or with anything else called `fixture`."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if getattr(target, "attr", getattr(target, "id", None)) == "fixture":
            return True
    return False


class Module:
    def __init__(  # pylint: disable=too-many-arguments
        self,
        source_code=None,
        mtime=None,
        ext="py",
        fs_fsha=None,
        filename=None,
        rootdir=None,
    ):
        self.filename = filename
        self.rootdir = rootdir
        self._blocks = None
        self._blocks_by_line = None
        self._same_name = {}
        # pytest finds the hooks and fixtures of a conftest.py by their names.
        self._names_stay = os.path.basename(filename or "") == "conftest.py"
        self.import_records = []
        self.mtime = mtime
        self._source_code = (
            None if source_code is None else textwrap.dedent(source_code)
        )
        self.fs_fsha = (
            fs_fsha or bytes_to_string_and_fsha(bytes(source_code, "utf-8"))[1]
        )
        self.ext = ext

    def dump_and_block(self, node, end, scope="", named=False):
        """The code as ast.dump(node, annotate_fields=False) shows it, minus functions.

        A function becomes a Block of its own, appended to self._blocks: its decorators,
        signature and body, the functions nested in it cut out again. The code around
        keeps nothing of it: a function can be added or removed without a change there,
        so only the tests that ran the function are affected. Where the mere name has
        an effect, "def name" stays (see _name_stays). `scope` is the dotted path of the
        enclosing classes and functions, `named` says that their methods are named,
        `end` is the last line the node can own. More can be understood from the
        examples in test_process_code.py.
        """
        if isinstance(node, FUNCTIONS):
            return self._function_block(node, end, scope, named)
        if isinstance(node, ast.AST):
            if isinstance(node, ast.ClassDef):
                scope = f"{scope}{node.name}."
                # A method can override an inherited one, or be inherited: by a class
                # of another file, which no fingerprint of this one shows. Only the
                # methods of a test class without bases are left to pytest to find.
                named = bool(
                    node.bases or node.keywords or not node.name.startswith("Test")
                )
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self.import_records.extend(import_records(node, module_scope=not scope))
            return self._dump_fields(node, end, scope, named)
        if isinstance(node, list):
            items = (
                self.dump_and_block(item, _next_lineno(node, i, end), scope, named)
                for i, item in enumerate(node)
            )
            return ", ".join(filter(None, items))  # a function may leave nothing
        return repr(node)

    def _dump_fields(self, node, end, scope, named=False):
        fields = (
            self.dump_and_block(value, end, scope, named)
            for _, value in ast.iter_fields(node)
        )
        return f"{node.__class__.__name__}({', '.join(fields)})"

    def _left_in_scope(self, node, named):
        """What the enclosing code keeps of a function: nothing, unless the function is
        found by its name, without a line of code that names it. Then "def name": a
        method (see `named`), a special method, a setup function or hook of pytest,
        anything in a conftest.py. A fixture also keeps its decorators there, because
        `autouse` or `scope` change the tests that do not request it."""
        name = node.name
        if _is_fixture(node):
            decorators = ", ".join(
                ast.dump(decorator, annotate_fields=False)
                for decorator in node.decorator_list
            )
            return f"def {name} {decorators}"
        if (
            named
            or self._names_stay
            or (name.startswith("__") and name.endswith("__"))
            or name in PYTEST_NAMES
            or name.startswith("pytest_")
        ):
            return f"def {name}"
        return ""

    def _function_block(self, node, end, scope, named):
        """Cut the function out; its lines are those of its body only.

        The decorators and the signature run when the enclosing code does, so their
        lines stay with it: a test that only imports the module does not get every
        function.
        """
        name = scope + node.name
        # Told apart by name, not by position: a function added above changes nothing
        # here. The count separates identical functions of the same name, e.g. in the
        # two branches of an `if`: a change of one must not hide behind the other.
        count = self._same_name[name] = self._same_name.get(name, 0) + 1
        code = self._dump_fields(node, end, f"{name}.")
        if end is None:  # not known from the statement that follows
            end = node.body[-1].end_lineno
        self._blocks.append(
            Block(_first_lineno(node.body[0]), end, f"{name}#{count}:{code}", name)
        )
        return self._left_in_scope(node, named)

    def _module_block(self, tree, end):
        code = self.dump_and_block(tree.body, end)
        if tree.body:
            self._blocks.append(
                Block(_first_lineno(tree.body[0]), end, code, "<module>")
            )

    @property
    def checksums(self):
        """Of each block, and one of the whole file (file_checksum)."""
        checksums = methods_to_checksums([block.checksum for block in self.blocks])
        return checksums + [self.file_checksum] if checksums else checksums

    @property
    def file_checksum(self):
        """Changes with any block, also when one is only added: no test's fingerprint
        has it, except the record that pytest collected this version of the file."""
        return methods_to_checksums(
            ["file:" + ",".join(str(block.crc) for block in self.blocks)]
        )[0]

    @property
    def blocks(self):
        if self._blocks is None:
            self._blocks = []
            lines = self.source_code.splitlines()
            if self.ext == "py":
                try:
                    tree = ast.parse(self.source_code, filename="<unknown>")
                    self._module_block(tree, len(lines))
                except SyntaxError:
                    # We can continue without blocks because no tests depending on this file will ever get executed,
                    # so no node depending on this checksum and mtime will ever be written to db.
                    pass
            else:
                self._blocks = [Block(1, len(lines), self.source_code)]
        return self._blocks

    @property
    def blocks_by_line(self):
        """Blocks in the order of their start, and for each line the indexes of those containing it.

        Built once per module: a fingerprint then costs its covered lines, not all blocks
        of the file. Blocks nest only as deep as functions do, so the index stays small.
        """
        if self._blocks_by_line is None:
            blocks = sorted(self.blocks, key=lambda block: block.start)
            by_line = {}
            for index, block in enumerate(blocks):
                for line in range(block.start, block.end + 1):
                    by_line.setdefault(line, []).append(index)
            self._blocks_by_line = blocks, by_line
        return self._blocks_by_line

    @property
    def source_code(self):
        if self._source_code is None:
            # Not read so far, because git had its fsha. The file may have changed since
            # git looked: the fsha and the blocks have to be of the same content.
            source_bytes = read_bytes(Path(self.rootdir) / self.filename)
            if source_bytes is None:
                self._source_code, self.fs_fsha = "", None
            else:
                self._source_code, fsha = bytes_to_string_and_fsha(source_bytes)
                if self.fs_fsha not in (fsha, git_blob_sha(source_bytes)):
                    self.fs_fsha = fsha
        return self._source_code

    @property
    def method_checksums(self):
        return self.checksums


def read_bytes(filename) -> Optional[bytes]:
    try:
        with open(filename, "rb") as file:
            return file.read()
    except FileNotFoundError:
        return None


def git_blob_sha(source_bytes: bytes) -> str:
    """The hash git has for a file with these bytes, if it stores them as they are."""
    return hashlib.sha1(b"blob %u\0" % len(source_bytes) + source_bytes).hexdigest()


def read_source_sha(filename: str):
    source_bytes = read_bytes(filename)
    if source_bytes is None:
        return None, None

    source, fsha = bytes_to_string_and_fsha(source_bytes)
    return source, fsha


class GitIndex(dict):
    """{path: blob sha} of the files git tracks and sees unmodified. `modified` has the
    tracked paths it sees modified or deleted: their sha is not known without reading."""

    modified = frozenset()


def noncached_get_files_shas(directory):
    all_shas = GitIndex()
    try:
        # Run inside `directory` so the printed paths are relative to it (they
        # are the keys testmon looks up); a pathspec argument would print paths
        # relative to the current working directory instead.
        result = run(
            ["git", "ls-files", "--stage", "-m"],
            cwd=directory or None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
    except (FileNotFoundError, NotADirectoryError, CalledProcessError):
        return all_shas

    modified_files = set()
    for line in result.stdout.splitlines():
        _, hsh, filename_with_junk = line.split(" ", 2)
        _, filename = filename_with_junk.split("\t", 1)
        if filename in all_shas:
            modified_files.add(filename)
        else:
            all_shas[filename] = hsh
    for modified_file in modified_files:
        del all_shas[modified_file]
    all_shas.modified = frozenset(modified_files)
    return all_shas


@lru_cache()
def get_files_shas(directory):
    return noncached_get_files_shas(directory)


def get_source_sha(directory: "str", filename: "str"):
    try:
        sha = get_files_shas(directory)[filename]
        return (None, sha)
    except KeyError:
        pass
    return read_source_sha(Path(directory) / filename)


def match_fingerprint_source(source_code, fingerprint, ext="py"):
    module = Module(source_code=source_code, ext=ext)
    return match_fingerprint(module, fingerprint)


def match_fingerprint(module: Module, fingerprint):
    if set(fingerprint) - set(module.checksums):
        return False
    return True


def root_fingerprint(module) -> [int]:
    """Checksum of the module-level code: all that is outside of the functions."""
    if module.ext != "py" or not module.blocks:
        return []
    # The block of the module body is appended last.
    return [module.blocks[-1].crc]


def create_fingerprint_source(source_code, lines, ext="py"):
    module = Module(source_code=source_code, ext=ext)
    return create_fingerprint(module, lines)


def create_fingerprint(module, covered_lines) -> [int]:
    """Checksums of the blocks which have a covered line, in the order of their start."""
    blocks, by_line = module.blocks_by_line
    hit = set()
    for line in covered_lines:
        hit.update(by_line.get(line, ()))
    return [blocks[index].crc for index in sorted(hit)]
