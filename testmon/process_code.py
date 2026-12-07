import ast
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


def _next_lineno(nodes, i, end):
    try:
        return nodes[i + 1].lineno - 1
    except IndexError:
        return end
    except AttributeError:
        return None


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
        self.counter = 0
        self.mtime = mtime
        self._source_code = (
            None if source_code is None else textwrap.dedent(source_code)
        )
        self.fs_fsha = (
            fs_fsha or bytes_to_string_and_fsha(bytes(source_code, "utf-8"))[1]
        )
        self.ext = ext

    def dump_and_block(self, node, end, name="unknown", into_block=False):
        """Frame of this method is taken from ast.dump
        Objective is to return a representation of python source code where
        all of the bodies of functions are replaced with 'transformed_into_block'
        string. The rest of the syntax tree is represented in the same way as
        in ast.dump(tree, annotate_fields=False). Of course the bodies of functions
        are not completely thrown away, they are transformed into Block() objects
        and appended to self.blocks. More can be probably understood from
        (at the time rather messy) test_process_code.py examples.
        """

        if isinstance(node, ast.AST):
            class_name = node.__class__.__name__
            fields = []
            for field_name, field_value in ast.iter_fields(node):
                transform_into_block = (
                    class_name in ("AsyncFunctionDef", "FunctionDef", "Module")
                ) and field_name == "body"
                fields.append(
                    (
                        field_name,
                        self.dump_and_block(
                            field_value,
                            end,
                            name=getattr(node, "name", "unknown"),
                            into_block=transform_into_block,
                        ),
                    )
                )
            return f"{class_name}({', '.join((field_value for field_name, field_value in fields))})"
        if isinstance(node, list):
            representations = []
            for i, item in enumerate(node):
                representations.append(
                    self.dump_and_block(item, _next_lineno(node, i, end))
                )
            if into_block and node:
                # Use last child's end_lineno only if end is not available (None)
                if end is None:
                    last_child = node[-1]
                    block_end = getattr(last_child, "end_lineno", None)
                else:
                    block_end = end
                self._blocks.append(
                    Block(
                        node[0].lineno,
                        block_end,
                        code=str(self.counter) + ":" + ", ".join(representations),
                        name=name,
                    )
                )
                self.counter += 1
                return "transformed_into_block"
            return ", ".join(representations)
        return repr(node)

    @property
    def checksums(self):
        return methods_to_checksums([block.checksum for block in self.blocks])

    @property
    def blocks(self):
        if self._blocks is None:
            self._blocks = []
            lines = self.source_code.splitlines()
            if self.ext == "py":
                try:
                    tree = ast.parse(self.source_code, filename="<unknown>")
                    self.dump_and_block(tree, len(lines), name="<module>")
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
        return methods_to_checksums([block.checksum for block in self.blocks])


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
