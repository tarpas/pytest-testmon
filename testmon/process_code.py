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


# The kinds of blocks of a Python file. A file that is not Python has one block, of no kind.
FUNCTION, NAME, BOUND = "function", "name", "bound"
GLOBAL, DECORATORS = "global", "decorators"
NAMES, MODULE = "names", "module"
GLOBAL_NAME, DECORATORS_NAME = "<global>", "<decorators>"
NAMES_NAME, MODULE_NAME = "<names>", "<module>"


class Reads:  # pylint: disable=too-few-public-methods
    """What the code of a block reads: identifiers, attribute chains on them, and the
    imports in it. An over-approximation: a local variable counts as well."""

    __slots__ = ("names", "attributes", "imports", "needs")

    def __init__(self):
        self.names = set()
        self.attributes = set()  # (dotted prefix, attribute): ("a.b", "X") for a.b.X
        # (alias, module, level, name); name is None for `import module`
        self.imports = []
        # (module, level, name) of the imports that run with the block and whose name
        # it does not read: the name has to be there, whatever its value.
        self.needs = []

    def update(self, other):
        self.names |= other.names
        self.attributes |= other.attributes
        self.imports += other.imports


class Block:  # pylint: disable=too-many-instance-attributes
    def __init__(self, start, end, code=0, name="", kind=None, reads=None):  # pylint: disable=too-many-arguments
        # assert start <= end
        self.start = start
        self.end = end
        self.name = name
        self.code = code
        self.kind = kind
        self.reads = reads
        self.index = None  # in Module.blocks
        self._crc = None

    @property
    def checksum(self):
        return self.code

    @property
    def crc(self):
        """Computed once: the global block of a big file is long and in every fingerprint."""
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
TYPE_ALIAS = getattr(ast, "TypeAlias", ())  # Python 3.12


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

# Module-level variables that pytest reads by their name.
PYTEST_VARIABLES = frozenset(
    {"pytestmark", "pytest_plugins", "collect_ignore", "collect_ignore_glob"}
)

# Decorators that act only when the function is called or looked up by its name. Every
# other one may register its function, so it goes into the decorator block of the module.
HARMLESS_DECORATORS = frozenset(
    {
        "staticmethod",
        "classmethod",
        "property",
        "setter",
        "getter",
        "deleter",
        "wraps",
        "cache",
        "lru_cache",
        "cached_property",
        "contextmanager",
        "asynccontextmanager",
        "abstractmethod",
        "overload",
        "override",
        "final",
    }
)
HARMLESS_PARTS = frozenset({"mark", "patch"})  # pytest.mark.x, patch.object

# Values that are neither a function nor a class, so pytest collects no test from them.
LITERALS = (
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.JoinedStr,
)


def dotted(node):
    """`a.b.c` for a chain of attributes on a name; None for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = dotted(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def registers(decorator):
    """Whether the decorator may register its function: every one but the harmless."""
    name = dotted(decorator.func if isinstance(decorator, ast.Call) else decorator)
    if not name:
        return True
    parts = name.split(".")
    return parts[-1] not in HARMLESS_DECORATORS and not HARMLESS_PARTS.intersection(
        parts
    )


def whole_module_global(filename):
    """Modules that pytest or Django read by name or by string: no name block for them."""
    path = (filename or "").replace(os.sep, "/")
    name = path.rsplit("/", 1)[-1]
    return (
        name in ("conftest.py", "urls.py")
        or "settings" in name
        or "/settings/" in f"/{path}"
    )


def is_dunder(name):
    return name.startswith("__") and name.endswith("__")


def is_type_checking(stmt):
    """`if TYPE_CHECKING:` without `else`: its body never runs."""
    return (
        isinstance(stmt, ast.If)
        and not stmt.orelse
        and (dotted(stmt.test) or "").rsplit(".", 1)[-1] == "TYPE_CHECKING"
    )


def target_names(target):
    """The names a plain assignment target binds; None for `a.b = ` and `a[i] = `."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names = []
        for element in target.elts:
            found = target_names(element)
            if found is None:
                return None
            names += found
        return names
    return None


def import_bindings(node):
    """(alias, module, level, name) for each name an import statement binds; name is None
    for `import module`, which binds the first part of a dotted module, or the alias."""
    if isinstance(node, ast.Import):
        return [
            (alias.asname, alias.name, 0, None)
            if alias.asname
            else (alias.name.split(".")[0], alias.name.split(".")[0], 0, None)
            for alias in node.names
        ]
    return [
        (alias.asname or alias.name, node.module or "", node.level, alias.name)
        for alias in node.names
    ]


def name_bindings(stmt):
    """[(name, text, Reads or None)] if the module-level statement only binds names,
    None if it belongs to the global block. An import has a text and its Reads for each
    name; an assignment has neither: its dump and what it reads are those of the statement.
    """
    found = None
    if isinstance(stmt, ast.Import):
        found = []
        for alias, binding in zip(stmt.names, import_bindings(stmt)):
            reads = Reads()
            reads.imports.append(binding)
            found.append((binding[0], f"import {alias.name} as {alias.asname}", reads))
    elif isinstance(stmt, ast.ImportFrom):
        if stmt.module == "__future__" or any(a.name == "*" for a in stmt.names):
            return None
        source = "." * stmt.level + (stmt.module or "")
        found = []
        for alias, binding in zip(stmt.names, import_bindings(stmt)):
            reads = Reads()
            reads.imports.append(binding)
            text = f"from {source} import {alias.name} as {alias.asname}"
            found.append((binding[0], text, reads))
    elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign, TYPE_ALIAS)):
        if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
            return None  # `name: type` binds nothing when the code runs
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        else:
            targets = [stmt.name if isinstance(stmt, TYPE_ALIAS) else stmt.target]
        found = []
        for target in targets:
            names = target_names(target)
            if names is None:
                return None
            found += [(name, None, None) for name in names]
    if found is None or any(is_dunder(name) for name, _, _ in found):
        return None
    return found


def pytest_reads(name, stmt):
    """Whether pytest reads the module-level name without code that names it: a variable
    it knows, or a name it collects as a test, unless the value cannot be one."""
    if name in PYTEST_VARIABLES or name.startswith("pytest_"):
        return True
    if not name.startswith(("test", "Test")):
        return False
    value = getattr(stmt, "value", None)
    return not isinstance(value, LITERALS)


def closure(names, reads):
    """`names`, the names their values read, and so on; reads: {name: Reads}."""
    seen, stack = set(), [name for name in names if name in reads]
    while stack:
        name = stack.pop()
        if name not in seen:
            seen.add(name)
            stack += [other for other in reads[name].names if other in reads]
    return seen


class Module:  # pylint: disable=too-many-instance-attributes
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
        # What reads need of the module-level code, see testmon.imports.NameGraph.
        # They are valid once `blocks` are there.
        self._around = ()  # indexes of the global block and the decorator block
        self.names_block = None  # index of the block that lists the bound names
        self.module_block = None  # index of the block of all module-level code
        self.name_blocks = {}  # name: index of its block
        self.bound_blocks = {}  # name: index of the block that only says it is bound
        self.bound = set()  # every name bound at module level
        self.import_aliases = {}  # name: [(module, level, imported name or None)]
        self.star_imports = []  # (module, level)
        self._reads = Reads()  # of the code being dumped
        self._depth = 0  # of nested functions
        self._decorated = []  # the parts of the decorator block
        self._decorator_reads = Reads()
        self.mtime = mtime
        self._source_code = (
            None if source_code is None else textwrap.dedent(source_code)
        )
        self.fs_fsha = (
            fs_fsha or bytes_to_string_and_fsha(bytes(source_code, "utf-8"))[1]
        )
        # A later lazy read may replace the digest Git reported at selection.
        self.initial_fsha = self.fs_fsha
        self.content_fsha = self.fs_fsha
        self.ext = ext

    def dump_and_block(self, node, end, scope="", named=False):
        """The code as ast.dump(node, annotate_fields=False) shows it, minus functions.

        A function becomes a Block of its own, appended to self._blocks: its decorators,
        signature and body, the functions nested in it cut out again. The code around
        keeps nothing of it: a function can be added or removed without a change there,
        so only the tests that ran the function are affected. Where the mere name has
        an effect, "def name" stays (see _left_in_scope). `scope` is the dotted path of the
        enclosing classes and functions, `named` says that their methods are named,
        `end` is the last line the node can own. What the code reads is collected on the
        way, into self._reads. More can be understood from the examples in
        test_process_code.py.
        """
        if isinstance(node, FUNCTIONS):
            # At module level, but under an `if` or `try`: no name block, so the code
            # around has to tell that the name is bound.
            return self._function_block(node, end, scope, named or not scope)
        if isinstance(node, ast.AST):
            kind = node.__class__
            if kind is ast.Name:
                if not scope:
                    self._reads.names.add(node.id)
                    if isinstance(node.ctx, ast.Store):
                        self.bound.add(node.id)
                elif isinstance(node.ctx, ast.Load):
                    # In a class or function, an assignment binds no module-level name.
                    self._reads.names.add(node.id)
            elif kind is ast.Attribute:
                prefix = dotted(node.value)
                if prefix:
                    self._reads.attributes.add((prefix, node.attr))
            elif kind is ast.arg:
                # A parameter: a fixture is requested by its name.
                self._reads.names.add(node.arg)
            elif kind is ast.Global:
                self._reads.names.update(node.names)
            elif kind is ast.ClassDef:
                if not scope:
                    self.bound.add(node.name)
                scope = f"{scope}{node.name}."
                # A method can override an inherited one, or be inherited: by a class
                # of another file, which no fingerprint of this one shows. Only the
                # methods of a test class without bases are left to pytest to find.
                named = bool(
                    node.bases or node.keywords or not node.name.startswith("Test")
                )
            elif kind in (ast.Import, ast.ImportFrom):
                self._import(node, scope)
            return self._dump_fields(node, end, scope, named)
        if isinstance(node, list):
            items = (
                self.dump_and_block(item, _next_lineno(node, i, end), scope, named)
                for i, item in enumerate(node)
            )
            return ", ".join(filter(None, items))  # a function may leave nothing
        return repr(node)

    def _import(self, node, scope):
        self.import_records.extend(import_records(node, module_scope=not scope))
        for alias, module, level, name in import_bindings(node):
            if name == "*":
                if not scope:
                    self.star_imports.append((module, level))
                continue
            self._reads.imports.append((alias, module, level, name))
            if not scope:
                self.bound.add(alias)
                self.import_aliases.setdefault(alias, []).append((module, level, name))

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
        anything in a conftest.py."""
        name = node.name
        if (
            named
            or self._names_stay
            or is_dunder(name)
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
        if not scope:
            self.bound.add(node.name)
        self._decorators(node, name)
        outer, self._reads = self._reads, Reads()
        self._depth += 1
        code = self._dump_fields(node, end, f"{name}.")
        self._depth -= 1
        reads, self._reads = self._reads, outer
        if self._depth:  # what a nested function reads, the one around it reads too
            outer.update(reads)
        if end is None:  # not known from the statement that follows
            end = node.body[-1].end_lineno
        self._blocks.append(
            Block(
                _first_lineno(node.body[0]),
                end,
                f"{name}#{count}:{code}",
                name,
                FUNCTION,
                reads,
            )
        )
        return self._left_in_scope(node, named)

    def _decorators(self, node, name):
        """The decorators that may register the function go into the decorator block too:
        they concern tests that never execute the function."""
        kept = [decorator for decorator in node.decorator_list if registers(decorator)]
        if not kept:
            return
        dumps = ", ".join(
            ast.dump(decorator, annotate_fields=False) for decorator in kept
        )
        self._decorated.append(f"def {name} {dumps}")
        for decorator in kept:
            for child in ast.walk(decorator):
                if isinstance(child, ast.Name):
                    self._decorator_reads.names.add(child.id)
                elif isinstance(child, ast.Attribute) and dotted(child.value):
                    self._decorator_reads.attributes.add(
                        (dotted(child.value), child.attr)
                    )

    def _statements(self, tree, end):
        """(name or None, text, Reads, statement, whether it runs) for each module-level
        statement, in source order: the name it binds if it only binds names (once for
        each name), None if it is global code. A function is cut out on the way."""
        whole = whole_module_global(self.filename)
        for i, stmt in enumerate(tree.body):
            stmt_end = _next_lineno(tree.body, i, end)
            if isinstance(stmt, FUNCTIONS):
                stays = self._function_block(stmt, stmt_end, "", False)
                if stays or whole:
                    yield None, f"def {stmt.name}", Reads(), stmt, True
                else:  # what the function reads, its own block reads
                    yield stmt.name, f"def {stmt.name}", Reads(), stmt, True
                continue
            inner, prefix, condition = [stmt], "", Reads()
            if is_type_checking(stmt) and not whole:
                if all(name_bindings(child) is not None for child in stmt.body):
                    inner, prefix = stmt.body, "TYPE_CHECKING: "
                    self._reads = condition
                    self.dump_and_block(stmt.test, stmt_end)
            for child in inner:
                self._reads = reads = Reads()
                code = self.dump_and_block(child, stmt_end)
                bindings = None if whole else name_bindings(child)
                if bindings is None:
                    yield None, code, reads, child, True
                    continue
                for name, text, own_reads in bindings:
                    self.bound.add(name)
                    own_reads = own_reads or reads
                    own_reads.update(condition)
                    yield name, prefix + (text or code), own_reads, child, not prefix

    def _module_blocks(self, tree, end):  # pylint: disable=too-many-locals
        """The blocks of the module-level code: a block for each name that statements
        only bind, the global block for the rest, the decorator block. And two that
        take the module as a whole: the names it binds, and all its code."""
        parts = []  # (name or None, text) in source order
        whole = []  # the texts of all statements, without the functions cut out
        exported = []  # the texts of the statements that name `__all__`
        name_reads, global_reads = {}, Reads()
        found_by_pytest, assigned = set(), set()
        imported = {}  # name: [(module, level, imported name)] of the imports that run
        for name, text, reads, stmt, runs in self._statements(tree, end):
            parts.append((name, text))
            if text and (name is None or not isinstance(stmt, FUNCTIONS)):
                whole.append(text)
            if "__all__" in reads.names:
                exported.append(text)
            if name is None:
                global_reads.update(reads)
                continue
            name_reads.setdefault(name, Reads()).update(reads)
            if not isinstance(stmt, FUNCTIONS):
                assigned.add(name)
                # A function that pytest finds keeps its name around it, see _left_in_scope.
                if pytest_reads(name, stmt):
                    found_by_pytest.add(name)
            if runs and isinstance(stmt, (ast.Import, ast.ImportFrom)):
                imported.setdefault(name, []).extend(
                    binding[1:] for binding in reads.imports if binding[3]
                )
        global_reads.update(self._decorator_reads)
        # The names that the global code reads belong to it, with those their values read.
        held = closure(global_reads.names | found_by_pytest, name_reads)
        for name in held:
            global_reads.update(name_reads[name])
        # An import that nothing here reads may be there for its effect: the global
        # block has it too.
        read = set(global_reads.names)
        for reads in name_reads.values():
            read |= reads.names
        for block in self._blocks:  # the functions
            read |= block.reads.names
        unread = set(imported) - held - read
        # An import runs with the global code, for every test of the module. Where no
        # code of the module reads the name, the import still needs it to be there.
        global_reads.needs = [
            needed for name in sorted(set(imported) - held) for needed in imported[name]
        ]

        name_texts = {}
        for name, text in parts:
            if name is not None and name not in held:
                name_texts.setdefault(name, []).append(text)
        names, bound = {}, {}
        for name, texts in name_texts.items():
            names[name] = Block(
                0, -1, f"{name}={'; '.join(texts)}", f"<name {name}>", NAME
            )
            names[name].reads = name_reads[name]
            self._blocks.append(names[name])
            if name in assigned:
                # The name without its value, for the imports that only need it to be
                # there. The name block of a function is `def name`: it serves as both.
                needs = Reads()
                needs.needs = imported.get(name, [])
                bound[name] = Block(
                    0, -1, f"bound {name}", f"<bound {name}>", BOUND, needs
                )
                self._blocks.append(bound[name])
        # What `from module import *` gives: a name that appears there can stand for
        # one that a test read from somewhere else. `__all__` decides, if there is one.
        public = sorted(
            name for name in self.bound if exported or not name.startswith("_")
        )
        self._blocks.append(
            Block(
                0,
                -1,
                f"names: {','.join(public)}|{'; '.join(exported)}",
                NAMES_NAME,
                NAMES,
            )
        )
        global_code = ", ".join(
            text
            for name, text in parts
            if text and (name is None or name in held or name in unread)
        )
        self._blocks.append(
            Block(1, max(end, 1), global_code, GLOBAL_NAME, GLOBAL, global_reads)
        )
        # Also without a decorator: the first one has to change a block that exists.
        # The prefix tells it from a global block without code.
        self._blocks.append(
            Block(
                1,
                max(end, 1),
                "decorators: " + "; ".join(self._decorated),
                DECORATORS_NAME,
                DECORATORS,
            )
        )
        # All module-level code in source order, as one text: what a test depends on
        # in a file where it executed a line, however its code reaches a name there
        # (`globals()[name]`, the order of two assignments, an effect of a statement).
        self._blocks.append(
            Block(1, max(end, 1), "module: " + ", ".join(whole), MODULE_NAME, MODULE)
        )
        self._finish()
        self.name_blocks = {name: block.index for name, block in names.items()}
        self.bound_blocks = {name: block.index for name, block in bound.items()}

    def _finish(self):
        """Number the blocks, and keep of their reads what can lead to another block."""
        for index, block in enumerate(self._blocks):
            block.index = index
            if block.kind in (GLOBAL, DECORATORS):
                self._around += (index,)
            elif block.kind == NAMES:
                self.names_block = index
            elif block.kind == MODULE:
                self.module_block = index
            reads = block.reads
            if reads is None:
                continue
            if block.kind in (FUNCTION, NAME):
                # A name that starts to exist changes what the code does, and no block
                # it depends on: the names it reads that the module binds are therefore
                # part of its text.
                block.code += "|" + ",".join(sorted(reads.names & self.bound))
            aliases = set(self.import_aliases).union(i[0] for i in reads.imports)
            reads.attributes = {
                (prefix, attribute)
                for prefix, attribute in reads.attributes
                if prefix.split(".", 1)[0] in aliases
            }
            if not self.star_imports:  # with one, any name may come from there
                reads.names &= self.bound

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
                    self._module_blocks(tree, len(lines))
                except SyntaxError:
                    # We can continue without blocks because no tests depending on this file will ever get executed,
                    # so no node depending on this checksum and mtime will ever be written to db.
                    self._blocks = []
            else:
                self._blocks = [Block(1, len(lines), self.source_code)]
        return self._blocks

    @property
    def around(self):
        """Indexes of the global block and the decorator block: what a test depends on
        in a file as soon as it executed or imported it."""
        self.blocks  # parses; pylint: disable=pointless-statement
        return self._around

    @property
    def blocks_by_line(self):
        """For each line, the indexes of the blocks with a range that contain it.

        Built once per module: a fingerprint then costs its covered lines, not all blocks
        of the file. Blocks nest only as deep as functions do, so the index stays small.
        The global block and the decorator block are not in it: any line gives both.
        """
        if self._blocks_by_line is None:
            by_line = {}
            for index, block in enumerate(self.blocks):
                if block.kind in (FUNCTION, None):
                    for line in range(block.start, block.end + 1):
                        by_line.setdefault(line, []).append(index)
            self._blocks_by_line = by_line
        return self._blocks_by_line

    def matches_digest(self, digest):
        # Workers read normalized content without consulting the Git index.
        # The index may instead contain the hash of the original CRLF bytes.
        return (
            self.fs_fsha is not None
            and self.fs_fsha == self.initial_fsha
            and digest in (self.fs_fsha, self.content_fsha)
        )

    def disk_changes(self):
        """None for unchanged source, otherwise the new checksums, if available.

        A digest-only entry must read its source anyway. If it disagrees with
        the digest there are no original blocks to compare against.
        """
        if self._source_code is None:
            before = self.fs_fsha
            _ = self.source_code
            return None if self.fs_fsha == before else frozenset()

        raw = read_bytes(Path(self.rootdir) / self.filename)
        if raw is None:
            return frozenset()
        if self.fs_fsha == git_blob_sha(raw) or (
            b"\r\n" in raw and self.fs_fsha == git_blob_sha(raw.replace(b"\r\n", b"\n"))
        ):
            return None
        source, _ = bytes_to_string_and_fsha(raw)
        return frozenset(
            Module(source_code=source, filename=self.filename, ext=self.ext).checksums
        )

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
                self.content_fsha = fsha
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
    """Checksums of the global block and the decorator block: what a test depends on in
    a module it only imports."""
    if module.ext != "py":
        return []
    blocks = module.blocks
    return [blocks[index].crc for index in module.around]


def create_fingerprint_source(source_code, lines, ext="py"):
    module = Module(source_code=source_code, ext=ext)
    return create_fingerprint(module, lines)


def covered_blocks(module, covered_lines) -> tuple:
    """Indexes (in module.blocks) of the blocks a test with these lines depends on: those
    with a covered line and, as it executed something in the file, those of
    Module.around and the block of all module-level code."""
    by_line = module.blocks_by_line
    hit = set()
    for line in covered_lines:
        hit.update(by_line.get(line, ()))
    if covered_lines:
        hit.update(module.around)
        if module.module_block is not None:
            hit.add(module.module_block)
    return tuple(sorted(hit))


def create_fingerprint(module, covered_lines) -> [int]:
    """Checksums of the blocks of covered_blocks."""
    blocks = module.blocks
    return [blocks[index].crc for index in covered_blocks(module, covered_lines)]
