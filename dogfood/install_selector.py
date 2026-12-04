"""Install a private copy of a release or working-tree wheel into the current env."""

import argparse
import ast
import configparser
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from wheel.wheelfile import WheelFile


# Match the longest spelling first, so Python names, CLI names and filenames
# each get their own separator. Keep the upstream URLs and survey branding.
NAMES = {
    "pytest-testmon": "pytest-testmon-stable",
    "no-testmon": "no-testmon-stable",
    "--testmon": "--testmon-stable",
    "--tmnet": "--tmnet-stable",
    ".testmondata": ".testmondata-stable",
    ".tmontmp": ".tmontmp-stable",
    ".testmoncoverage": ".testmoncoverage-stable",
    "environment_expression": "environment_expression_stable",
    "TESTMON": "TESTMON_STABLE",
    "TMNET": "TMNET_STABLE",
    "testmon": "testmon_stable",
    "tmnet": "tmnet_stable",
}
UPSTREAM = r"Help shape testmon!|https://github\.com/tarpas/pytest-testmon\b|testmon\.(?:org|net)\b"
SPELLINGS = re.compile(UPSTREAM + "|" + "|".join(map(re.escape, NAMES)))


def rename(text):
    return SPELLINGS.sub(lambda m: NAMES.get(m[0], m[0]), text)


def check_names(text, filename):
    for match in SPELLINGS.finditer(text):
        expected = NAMES.get(match[0])
        if expected and not text.startswith(expected, match.start()):
            raise ValueError(f"{filename}: residual identifier {match[0]!r}")


def check_options(source, filename):
    """Catch newly registered options, destinations or ini keys without a known prefix."""
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr == "addini":
            names = call.args[:1]
        elif call.func.attr == "addoption":
            names = call.args + [kw.value for kw in call.keywords if kw.arg == "dest"]
        else:
            continue
        for name in names:
            if not isinstance(name, ast.Constant) or "stable" not in name.value:
                raise ValueError(
                    f"{filename}: unnamespaced registration {ast.unparse(name)}"
                )


def build_selector(original):
    dist, version, tags = original.name.split("-", 2)
    stable_version = version + (".stable" if "+" in version else "+stable")
    selector = original.with_name(f"{dist}_stable-{stable_version}-{tags}")
    with WheelFile(original) as src, WheelFile(selector, "w") as dst:
        for path in src.namelist():
            if path == src.record_path or path.endswith("/"):
                continue
            data = src.read(path)
            if path.startswith(src.dist_info_path + "/"):
                target = path.replace(src.dist_info_path, dst.dist_info_path, 1)
                if path.endswith(("/METADATA", "/entry_points.txt", "/top_level.txt")):
                    text = rename(data.decode())
                    if path.endswith("/METADATA"):
                        text, count = re.subn(
                            rf"^Version: {re.escape(version)}(?=\r?$)",
                            f"Version: {stable_version}",
                            text,
                            count=1,
                            flags=re.MULTILINE,
                        )
                        if not count:
                            raise ValueError(f"{path}: missing version {version}")
                    # pytester clears PYTEST_ADDOPTS and rediscovers pytest11
                    # plugins. Only the outer session explicitly loads this one.
                    if path.endswith("/entry_points.txt"):
                        text = text.replace("[pytest11]", "[pytest11_stable]")
                    check_names(text, path)
                    data = text.encode()
            else:
                target = rename(path)
                check_names(target, path)
                if path.endswith(".py"):
                    source = rename(data.decode())
                    check_names(source, path)
                    check_options(source, path)
                    data = source.encode()
            dst.writestr(target, data)
    return selector


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", nargs="?", default="release", choices=("release", "head")
    )
    args = parser.parse_args()
    pip = [sys.executable, "-m", "pip"]
    with tempfile.TemporaryDirectory() as temp:
        project = Path(__file__).resolve().parents[1]
        if args.source == "release":
            config = configparser.ConfigParser(interpolation=None)
            config.read(project / "tox.ini", encoding="utf-8")
            project = "pytest-testmon==" + config["dogfood"]["release"]
        subprocess.run([*pip, "wheel", "--no-deps", "-w", temp, project], check=True)
        (original,) = Path(temp).glob("*.whl")
        selector = build_selector(original)
        subprocess.run(
            [*pip, "install", "--no-deps", "--force-reinstall", selector], check=True
        )


if __name__ == "__main__":
    main()
