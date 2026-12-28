import sys

import pytest

from testmon.imports import (
    STAR,
    ImportGraph,
    NameGraph,
    imports_exports,
    parse_imports,
)
from testmon.process_code import Module


def test_parse_imports():
    imports, exports = parse_imports(
        "import a.b\n"
        "import c as d\n"
        "from .m import x as y, z\n"
        "from .. import n\n"
        "from p import *\n"
        "def f():\n"
        "    import lazy\n"
    )
    assert imports == [
        ("a.b", 0, None),
        ("c", 0, None),
        ("m", 1, "x"),
        ("m", 1, "z"),
        ("", 2, "n"),
        ("p", 0, STAR),
        ("lazy", 0, None),
    ]
    assert exports == {
        "y": ("m", 1, "x"),
        "z": ("m", 1, "z"),
        "n": ("", 2, "n"),
        STAR: [("p", 0, STAR)],
    }


def test_parse_imports_syntax_error():
    assert parse_imports("def (:") == ([], {})


def test_nested_scopes_keep_dependencies_without_rebinding_module_exports():
    source = (
        "if available:\n    from provider import value as shared\n"
        "class C:\n    from other import shared\n"
        "async def f():\n    from third import shared\n"
    )
    expected = (
        [("provider", 0, "value"), ("other", 0, "shared"), ("third", 0, "shared")],
        {"shared": ("provider", 0, "value")},
    )
    assert parse_imports(source) == expected
    module = Module(source_code=source)
    assert module.blocks
    assert imports_exports(module.import_records) == expected


def test_installed_packages_are_not_project_files():
    graph = ImportGraph(sys.prefix)
    graph._index_modules()
    assert "pytest" in sys.modules
    assert pytest.__name__ not in graph._files


class Sources:
    """Stands in for the SourceTree: modules by file name."""

    def __init__(self, **sources):
        self.cache = {
            name.replace(".", "/") + ".py": Module(source, filename=name + ".py")
            for name, source in sources.items()
        }
        self.index = (
            {name: name.replace(".", "/") + ".py" for name in sources},
            {
                name.replace(".", "/") + ".py": name.rpartition(".")[0]
                for name in sources
            },
        )

    def get_file(self, filename):
        return self.cache.get(filename)


def reached(sources, filename, block, indexed=True):
    """The names of the blocks that a block of `filename` leads to, itself left out."""
    graph = NameGraph(sources)
    graph.use(sources.index if indexed else None)
    module = sources.get_file(filename)
    (index,) = [b.index for b in module.blocks if b.name == block]
    found = graph.reached(filename, (index,))
    names = {
        (file, b.name)
        for file, checksums in found.items()
        for b in sources.get_file(file).blocks
        if b.crc in checksums
    }
    return sorted(names - {(filename, block)})


class TestNameGraph:
    """A name leads to the block that binds it, and on to what that block reads."""

    SOURCES = {
        "consts": "BASE = 5\nOTHER = 1\n\nclass Kind:\n    pass\n\ndef make():\n    pass\n",
        "derived": "from consts import BASE\nLIMIT = BASE * 2\n",
        "pkg.api": "from .impl import *\nfrom . import impl\n",
        "pkg.impl": "from consts import OTHER\nVALUE = OTHER\n",
    }

    @pytest.mark.parametrize(
        "lib, expected",
        [
            (
                "LOCAL = 1\n\ndef f():\n    return LOCAL\n",
                [("lib.py", "<name LOCAL>")],
            ),
            (
                "from derived import LIMIT\n\ndef f():\n    return LIMIT\n",
                [
                    ("consts.py", "<name BASE>"),
                    ("derived.py", "<name BASE>"),
                    ("derived.py", "<name LIMIT>"),
                    ("lib.py", "<name LIMIT>"),
                ],
            ),
            (
                "import consts\n\ndef f():\n    return consts.BASE\n",
                [("consts.py", "<name BASE>"), ("lib.py", "<name consts>")],
            ),
            (
                "def f():\n    from consts import make\n    return make\n",
                [("consts.py", "<name make>")],
            ),
            # a class is bound by the global block, which the decorator block goes with
            (
                "from consts import Kind\n\ndef f():\n    return Kind\n",
                [
                    ("consts.py", "<decorators>"),
                    ("consts.py", "<global>"),
                    ("lib.py", "<name Kind>"),
                ],
            ),
            # through a star import, and on through the import of the name it binds
            (
                "from pkg.api import VALUE\n\ndef f():\n    return VALUE\n",
                [
                    ("consts.py", "<name OTHER>"),
                    ("lib.py", "<name VALUE>"),
                    ("pkg/api.py", "<decorators>"),
                    ("pkg/api.py", "<global>"),
                    ("pkg/impl.py", "<name OTHER>"),
                    ("pkg/impl.py", "<name VALUE>"),
                    ("pkg/impl.py", "<names>"),  # of the star source
                ],
            ),
            # a submodule by its dotted name, and a module that another one imports
            (
                "import pkg.api\n\ndef f():\n    return pkg.api.impl.VALUE\n",
                [
                    ("consts.py", "<name OTHER>"),
                    ("lib.py", "<name pkg>"),
                    ("pkg/api.py", "<name impl>"),
                    ("pkg/impl.py", "<name OTHER>"),
                    ("pkg/impl.py", "<name VALUE>"),
                    ("pkg/impl.py", "<names>"),
                ],
            ),
            # no binding is seen: the global block stands in
            (
                "from consts import MISSING\n\ndef f():\n    return MISSING\n",
                [
                    ("consts.py", "<decorators>"),
                    ("consts.py", "<global>"),
                    ("lib.py", "<name MISSING>"),
                ],
            ),
            ("def f(value):\n    return len(value)\n", []),
        ],
    )
    def test_what_a_function_leads_to(self, lib, expected):
        sources = Sources(lib=lib, **self.SOURCES)
        assert reached(sources, "lib.py", "f") == expected

    def test_without_the_module_index_names_stay_in_their_module(self):
        lib = "from derived import LIMIT\n\ndef f():\n    return LIMIT\n"
        sources = Sources(lib=lib, **self.SOURCES)
        assert reached(sources, "lib.py", "f", indexed=False) == [
            ("lib.py", "<name LIMIT>")
        ]

    def test_global_block_leads_to_the_base_class_of_another_module(self):
        sources = Sources(
            base="class Base:\n    pass\n",
            child="from base import Base\n\nclass Child(Base):\n    pass\n",
        )
        assert reached(sources, "child.py", "<global>") == [
            ("base.py", "<decorators>"),
            ("base.py", "<global>"),
            ("child.py", "<decorators>"),
        ]

    def test_import_that_runs_needs_the_name_and_not_its_value(self):
        """The global block runs the imports of its module. A name they import has to be
        bound where it comes from, and on through a re-export to where it is defined."""
        sources = Sources(
            lib="from api import LIMIT, make, Kind\n",
            api="from impl import LIMIT, make, Kind\n",
            impl="LIMIT = 1\n\ndef make():\n    pass\n\nclass Kind:\n    pass\n",
        )
        assert reached(sources, "lib.py", "<global>") == [
            ("api.py", "<bound Kind>"),
            ("api.py", "<bound LIMIT>"),
            ("api.py", "<bound make>"),
            ("impl.py", "<bound LIMIT>"),
            ("impl.py", "<decorators>"),  # a class is bound by the global block
            ("impl.py", "<global>"),
            ("impl.py", "<name make>"),  # `def make`, no more
        ]

    @pytest.mark.parametrize(
        "lib, expected",
        [
            (
                "from facade import config\n\ndef f():\n    return config.LIMIT\n",
                [
                    ("facade.py", "<name config>"),
                    ("lib.py", "<name config>"),
                    ("pkg/values.py", "<name LIMIT>"),
                ],
            ),
            (
                "def f():\n    from facade import config\n    return config.LIMIT\n",
                [("facade.py", "<name config>"), ("pkg/values.py", "<name LIMIT>")],
            ),
        ],
        ids=["module level", "in the function"],
    )
    def test_module_imported_from_a_module_that_imports_it(self, lib, expected):
        """`config` is `pkg.values`, by the import in `facade`."""
        sources = Sources(
            lib=lib,
            facade="from pkg import values as config\n",
            **{"pkg.values": "LIMIT = 1\n"},
        )
        assert reached(sources, "lib.py", "f") == expected

    def test_star_sources_are_watched_for_names_that_appear(self):
        """`overrides` does not bind LIMIT. If it starts to, its name stands for the
        one of `defaults`: the block of the names it binds changes then."""
        sources = Sources(
            lib="from defaults import *\nfrom overrides import *\n\n"
            "def f():\n    return LIMIT\n",
            defaults="LIMIT = 1\n",
            overrides="OTHER = 2\n",
        )
        assert reached(sources, "lib.py", "f") == [
            ("defaults.py", "<name LIMIT>"),
            ("defaults.py", "<names>"),
            ("lib.py", "<decorators>"),
            ("lib.py", "<global>"),
            ("overrides.py", "<names>"),
        ]

    def test_cycle_ends(self):
        sources = Sources(a="from b import B\nA = B\n", b="from a import A\nB = A\n")
        assert reached(sources, "a.py", "<name A>") == [
            ("a.py", "<name B>"),
            ("b.py", "<name A>"),
            ("b.py", "<name B>"),
        ]

    def test_another_index_forgets_what_was_found(self):
        lib = "from consts import BASE\n\ndef f():\n    return BASE\n"
        sources = Sources(lib=lib, **self.SOURCES)
        graph = NameGraph(sources)
        graph.use(None)
        assert list(graph.reached("lib.py", (0,))) == ["lib.py"]
        graph.use(sources.index)
        assert sorted(graph.reached("lib.py", (0,))) == ["consts.py", "lib.py"]


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive import root")
def test_local_import_root_with_different_case(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "helper.py").write_text("VALUE = 1")
    monkeypatch.setattr(sys, "path", [str(src).swapcase()])
    assert list(ImportGraph(tmp_path)._local_candidates({"helper"})) == [
        "src/helper.py"
    ]
