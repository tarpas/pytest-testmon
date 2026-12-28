"""Import dependencies: project modules a file imports, found statically.

A test that only reads a constant, a class attribute or a generated method
(dataclass, NamedTuple) of a module executes no line there, so coverage does not
record the module. The import statements of the files the test did execute tell
us about such modules; the test then depends on their module-level code.

Import statements are read from the source (ast). Names are resolved through
sys.modules, so a module counts only if it was really imported in this process.
`from package import name` is followed through re-exports to the module that
defines `name`, instead of depending on everything the package imports.

NameGraph follows the names that the blocks of a test read, to the blocks that bind
them: in the same module, or across an import in another one. An import that runs
without its name being read leads to the block that only says the name is bound.
"""

import ast
import os
import sys
import sysconfig
from importlib.util import resolve_name
from pathlib import Path

from testmon.process_code import import_records, read_source_sha

STAR = "*"


def imports_exports(records):
    """Return (imports, exports) for the records of process_code.import_records.

    imports is a list of (module, level, name).
    exports maps a name bound by `from ... import` to its import, and STAR to
    the list of star imports; it is used to follow re-exports.
    """
    imports = []
    exports = {}
    for module, level, name, exported in records:
        record = (module, level, name)
        imports.append(record)
        if exported == STAR:
            exports.setdefault(STAR, []).append(record)
        elif exported:
            exports[exported] = record
    return imports, exports


def parse_imports(source_code):
    try:
        tree = ast.parse(source_code)
    except (SyntaxError, ValueError):
        return [], {}
    return imports_exports(import_records(tree))


def absolute(module, level, package):
    """The absolute name of a module imported from a file of `package`, or None."""
    if not level:
        return module
    try:
        return resolve_name("." * level + module, package)
    except (ImportError, ValueError, TypeError):
        return None


class ImportGraph:
    """Resolves the import dependencies of project files.

    Has to live in the process that ran the tests (under xdist: the worker),
    because only its sys.modules knows the imported modules.

    With a source_tree, the import statements come from the parse that testmon
    does anyway for the fingerprints of the same process.
    """

    def __init__(self, rootdir, source_tree=None):
        self.rootdir = str(rootdir)
        self.source_tree = source_tree
        # Module files are matched by prefix: resolving every path is too slow.
        self._prefixes = {
            os.path.normcase(os.path.join(root, ""))
            for root in (self.rootdir, os.path.realpath(self.rootdir))
        }
        # Installed packages are not project files, also when the virtualenv
        # is inside rootdir (the collector omits the same paths from coverage).
        self._omit = tuple(
            os.path.normcase(os.path.join(path, ""))
            for key, path in sysconfig.get_paths().items()
            if key.endswith("lib")
        )
        self._parsed = {}
        self._worker_digests = None
        self._names = None
        self._files = None
        self._dependencies = {}

    def refresh(self):
        """Forget what was resolved through sys.modules; it grows during a run."""
        self._names = None
        self._files = None
        self._dependencies = {}

    def _index_modules(self):
        self._names = {}
        self._files = {}
        for name, module in list(sys.modules.items()):
            filename = getattr(module, "__file__", None)
            if not filename or not filename.endswith(".py"):
                continue
            key = os.path.normcase(filename)
            if key.startswith(self._omit):
                continue
            for prefix in self._prefixes:
                if key.startswith(prefix):
                    break
            else:
                continue
            relpath = filename[len(prefix) :].replace(os.sep, "/")
            self._files[name] = relpath
            if hasattr(module, "__path__"):
                package = name
            else:
                package = name.rpartition(".")[0]
            # A file can be imported under several names; any of them resolves
            # its relative imports the same way.
            self._names.setdefault(relpath, package)

    def _parse(self, filename):
        if filename not in self._parsed:
            module = self.source_tree and self.source_tree.get_file(filename)
            if module:
                module.blocks  # parses; pylint: disable=pointless-statement
                parsed = imports_exports(module.import_records)
            else:
                source_code, digest = read_source_sha(Path(self.rootdir) / filename)
                if self._worker_digests is not None:
                    self._worker_digests[filename] = digest
                parsed = parse_imports(source_code or "")
            self._parsed[filename] = parsed
        return self._parsed[filename]

    def index(self):
        """(module name -> file, file -> package) of the project modules imported so
        far: what NameGraph needs from the process that ran the tests."""
        if self._names is None:
            self._index_modules()
        return self._files, self._names

    def _follow(self, record, package, found, seen):
        """Add the files which `record`, imported from `package`, depends on."""
        module, level, name = record
        target = absolute(module, level, package)
        if not target:
            return
        if name and name != STAR and f"{target}.{name}" in self._files:
            # from package import submodule
            found.add(self._files[f"{target}.{name}"])
            return
        filename = self._files.get(target)
        if not filename or (filename, name) in seen:
            return
        seen.add((filename, name))
        found.add(filename)
        if not name:
            return
        # The name may be re-exported: defined in another module and imported here.
        exports = self._parse(filename)[1]
        target_package = self._names.get(filename, "")
        if name != STAR and name in exports:
            self._follow(exports[name], target_package, found, seen)
        else:
            for star_record in exports.get(STAR, []):
                self._follow(
                    (star_record[0], star_record[1], name), target_package, found, seen
                )

    def dependencies(self, filename):
        """Project files that `filename` imports, as paths relative to rootdir."""
        if self._names is None:
            self._index_modules()
        if filename not in self._dependencies:
            found = set()
            if filename.endswith(".py") and filename in self._names:
                package = self._names[filename]
                for record in self._parse(filename)[0]:
                    self._follow(record, package, found, set())
            found.discard(filename)
            self._dependencies[filename] = found
        return self._dependencies[filename]

    def snapshot_imports(self, test_files, *, worker=False):
        """Remember project imports. Only workers return digests to send back."""
        tree = self.source_tree
        if not test_files or (tree is None and not worker):
            return None
        _, packages = self.index()
        if worker:
            # Reuse the lightweight import parse. Leave Git and block
            # fingerprints to the controller.
            self._worker_digests = {}
        for filename in test_files:
            # Keep the original blocks for direct from-imports, so a change
            # to one function need not invalidate unrelated imports.
            self.dependencies(filename)

        # Include local imports inside the helpers we already had to parse.
        pending = set()
        for filename, (records, _) in self._parsed.items():
            for module, level, name in records:
                target = absolute(module, level, packages.get(filename))
                if not target:
                    continue
                if (
                    name
                    and name != STAR
                    and (
                        target not in sys.modules
                        or hasattr(sys.modules[target], "__path__")
                    )
                ):
                    target = f"{target}.{name}"
                while target and target not in sys.modules:
                    pending.add(target)
                    target = target.rpartition(".")[0]
        files = set(packages)  # includes fixtures and transitive imports
        if pending:
            files.update(self._local_candidates(pending))
        if worker:
            versions, self._worker_digests = self._worker_digests, None
            for name in files.difference(versions):
                try:
                    versions[name] = read_source_sha(Path(self.rootdir) / name)[1]
                except (OSError, SyntaxError, UnicodeError, LookupError):
                    versions[name] = None
            return versions

        # A lazy read above may have replaced fs_fsha. remember() takes the
        # original digest, before any reads made by the import graph.
        tree.versions = {}
        for filename in files:
            tree.remember(filename)
        return None

    def _local_candidates(self, pending):
        """Possible lazy imports. Do not import them or add dependency edges."""
        root = Path(self.rootdir).resolve()
        roots = {root}
        prefixes = tuple(self._prefixes)
        for path in sys.path:
            if not isinstance(path, str):
                continue
            try:
                if not os.path.normcase(os.path.abspath(path)).startswith(prefixes):
                    continue
                local = Path(path).resolve()
                if local.is_relative_to(root) and not os.path.normcase(
                    str(local) + os.sep
                ).startswith(self._omit):
                    roots.add(local)
            except (OSError, RuntimeError, ValueError):
                continue
        for name in pending:
            parts = name.split(".")
            for folder in roots:
                candidate = folder.joinpath(*parts)
                for path in (candidate.with_suffix(".py"), candidate / "__init__.py"):
                    try:
                        if path.is_file() and path.resolve().is_relative_to(root):
                            yield path.relative_to(root).as_posix()
                    except (OSError, RuntimeError):
                        continue

    def nodes_imports(self, nodes_files_lines):
        """For each test: the files imported by the files it executed, in which
        it executed nothing itself."""
        self.refresh()
        result = {}
        for test_name, covered_files in nodes_files_lines.items():
            imported = set()
            for filename in covered_files:
                imported.update(self.dependencies(filename))
            imported.difference_update(covered_files)
            if imported:
                result[test_name] = sorted(imported)
        return result


class NameGraph:
    """The blocks that a block leads to by the names it reads.

    A name is resolved to the block that binds it: a name block or the global block
    of the same module or, across an import, of another one. That block reads names
    too, so the search goes on from there. The module index comes from the process
    that ran the tests (ImportGraph.index); without it, names are followed inside
    their module only.
    """

    def __init__(self, source_tree):
        self.source_tree = source_tree
        self._files = {}  # module name -> file
        self._packages = {}  # file -> package
        self._edges = {}  # (file, block index) -> the blocks it reads
        self._closures = {}  # (file, block index) -> all it leads to, with itself
        self._reached = {}  # (file, block indexes) -> {file: checksums}

    def use(self, index):
        """Take the module index; what was found with another one is forgotten."""
        files, packages = index or ({}, {})
        if files != self._files or packages != self._packages:
            self._files, self._packages = dict(files), dict(packages)
            self._edges, self._closures, self._reached = {}, {}, {}

    def reached(self, filename, indexes):
        """{file: checksums} of the given blocks of `filename` and of all the blocks
        that they read, directly or through other blocks."""
        key = (filename, indexes)
        if key not in self._reached:
            found = {}
            nodes = set()
            for index in indexes:
                nodes |= self._closure((filename, index))
            for file, index in nodes:
                crc = self.source_tree.get_file(file).blocks[index].crc
                found.setdefault(file, set()).add(crc)
            self._reached[key] = found
        return self._reached[key]

    def _closure(self, start):
        if start not in self._closures:
            seen, stack = {start}, [start]
            while stack:
                node = stack.pop()
                known = self._closures.get(node)
                if known is not None:
                    seen |= known
                    continue
                for target in self._targets(node):
                    if target not in seen:
                        seen.add(target)
                        stack.append(target)
            self._closures[start] = frozenset(seen)
        return self._closures[start]

    def _module(self, filename):
        module = self.source_tree.get_file(filename)
        if module is None or module.ext != "py":
            return None
        module.blocks  # parses; pylint: disable=pointless-statement
        return module

    def _file(self, filename, module, level):
        """(absolute name, file) of a module imported in `filename`."""
        name = absolute(module, level, self._packages.get(filename))
        return name, self._files.get(name)

    def _targets(self, node):
        """The blocks that bind what the block reads."""
        if node not in self._edges:
            self._edges[node] = targets = set()
            filename, index = node
            module = self._module(filename)
            reads = module.blocks[index].reads if module else None
            if reads is not None:
                seen = set()
                for name in reads.names:
                    self._bind(filename, name, targets, seen)
                # The modules that a name stands for by an import in the block's own
                # code; those of the imports at module level are added as needed.
                modules = {}
                for alias, imported, level, name in reads.imports:
                    target, file = self._file(filename, imported, level)
                    if name is None:
                        modules.setdefault(alias, set()).add(target)
                    elif f"{target}.{name}" in self._files:
                        modules.setdefault(alias, set()).add(f"{target}.{name}")
                    elif file:
                        self._bind(file, name, targets, seen, imported=True)
                        # the name may be a module that `target` imports
                        modules.setdefault(alias, set()).update(
                            self._aliased(file, name)
                        )
                for imported, level, name in reads.needs:
                    target, file = self._file(filename, imported, level)
                    if file and f"{target}.{name}" not in self._files:
                        self._bind(file, name, targets, seen, True, exists=True)
                for prefix, attribute in reads.attributes:
                    for target in self._modules(filename, prefix, modules):
                        file = self._files.get(target)
                        if file and f"{target}.{attribute}" not in self._files:
                            self._bind(file, attribute, targets, seen, imported=True)
                targets.discard(node)
        return self._edges[node]

    def _modules(self, filename, dotted, known):
        """The modules that `dotted` stands for in `filename`; known: {dotted: modules}.

        Each part after the first is a submodule, or a name that the module before it
        binds to a module by an import.
        """
        if dotted not in known:
            before, _, part = dotted.rpartition(".")
            if not before:
                known[dotted] = self._aliased(filename, dotted)
            else:
                found = set()
                for target in self._modules(filename, before, known):
                    if f"{target}.{part}" in self._files:
                        found.add(f"{target}.{part}")
                    elif target in self._files:
                        found |= self._aliased(self._files[target], part)
                known[dotted] = found
        return known[dotted]

    def _aliased(self, filename, alias, seen=None):
        """The modules that a module-level name of `filename` is bound to by imports,
        also when it is imported from a module that got it by an import itself."""
        seen = set() if seen is None else seen
        found = set()
        module = self._module(filename)
        if module is None or (filename, alias) in seen:
            return found
        seen.add((filename, alias))
        for imported, level, name in module.import_aliases.get(alias, ()):
            target, file = self._file(filename, imported, level)
            if name is None:
                found.add(target)
            elif f"{target}.{name}" in self._files:
                found.add(f"{target}.{name}")
            elif file:
                found |= self._aliased(file, name, seen)
        return found

    def _bind(self, filename, name, targets, seen, imported=False, exists=False):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        """Add the block of `filename` that binds `name`; return whether there is one.

        imported: another module names it (`from module import name`, `module.name`).
        Then the global block stands in when no binding is seen, as for a name bound
        by `globals()` or a module's `__getattr__`.
        exists: the value is not read, so the block that only says the name is bound
        is enough.
        """
        if (filename, name, exists) in seen:
            return False
        seen.add((filename, name, exists))
        module = self._module(filename)
        if module is None:
            return False
        # A name that a star import starts to bring in can stand for this one, wherever
        # it is bound now: the names that each star source binds are a block.
        sources = [
            self._file(filename, star, level)[1] for star, level in module.star_imports
        ]
        for file in filter(None, sources):
            source = self._module(file)
            if source is not None and source.names_block is not None:
                targets.add((file, source.names_block))
        index = module.bound_blocks.get(name) if exists else None
        if index is None:
            index = module.name_blocks.get(name)
        if index is not None:
            targets.add((filename, index))
            return True
        found = name in module.bound
        if not found:
            for file in filter(None, sources):
                if self._bind(file, name, targets, seen, exists=exists):
                    found = True  # also the star import is needed: the global block
        if found or imported:
            targets.update((filename, index) for index in module.around)
        return found
