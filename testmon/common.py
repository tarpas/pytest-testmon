import logging
import os
import re
from subprocess import run, CalledProcessError, TimeoutExpired, DEVNULL, PIPE

try:
    # Python >= 3.8
    import importlib.metadata

    def get_system_packages_raw():
        return (
            (pkg.metadata["Name"], pkg.version)
            for pkg in importlib.metadata.distributions()
        )

except ImportError:
    # Python < 3.7
    import pkg_resources

    def get_system_packages_raw():
        return (
            (pkg.project_name, pkg.version)
            for pkg in pkg_resources.working_set  # pylint: disable=not-an-iterable
        )


from pathlib import Path

from typing import TypedDict, List, Dict


class FileFp(TypedDict):
    filename: str
    method_checksums: List[int] = None
    mtime: float = None  # optimization helper, not really a part of the data structure fundamentally
    fsha: int = None  # optimization helper, not really a part of the data structure fundamentally
    fingerprint_id: int = None  # optimization helper,


TestName = str

TestFileFps = Dict[TestName, List[FileFp]]

Duration = float
Failed = bool


class DepsNOutcomes(TypedDict):
    deps: List[FileFp]
    failed: Failed
    duration: Duration
    forced: bool = None


TestExecutions = Dict[TestName, DepsNOutcomes]


def dummy():
    pass


def get_logger(name):
    formatter = logging.Formatter("%(levelname)s: %(message)s")
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    # Configure the logger
    tm_logger = logging.getLogger(name)
    tm_logger.setLevel(logging.INFO)
    tm_logger.addHandler(handler)
    return tm_logger


logger = get_logger(__name__)


def get_system_packages(ignore=None):
    if not ignore:
        ignore = set(("pytest-testmon", "pytest-testmon"))
    return ", ".join(
        sorted(
            {
                f"{package} {version}"
                for (package, version) in get_system_packages_raw()
                if package not in ignore and package != "UNKNOWN" and version != "0.0.0"
            }
        )
    )


def drop_patch_version(system_packages):
    return re.sub(
        r"\b([\w_-]+\s\d+\.\d+)\.\w+\b",  # extract (Package M.N).P / drop .patch
        r"\1",
        system_packages,
    )


# Package names and versions cannot contain this delimiter. Both storage
# protocols carry the package string and use it to identify compatible results.
FINGERPRINT_POLICY_SEPARATOR = ";fingerprint="


#
# .git utilities
#
def git_path(start_path=None):  # parent dirs only
    start_path = Path(start_path or os.getcwd()).resolve()
    current_path = start_path
    while current_path != current_path.parent:  # '/'.parent == '/'
        path = current_path / ".git"
        if path.exists() and path.is_dir():
            return str(path)
        current_path = current_path.parent
    return None


def git_current_branch(path=None):
    path = git_path(path)
    if not path:
        return None
    git_head_file = os.path.join(path, "HEAD")
    try:
        with open(git_head_file, "r", encoding="utf8") as head_file:
            head_content = head_file.read().strip()
        if head_content.startswith("ref: refs/heads/"):
            # Branch names may contain slashes, e.g. ref: refs/heads/feature/foo
            return head_content[len("ref: refs/heads/") :]
    except FileNotFoundError:
        pass
    return None


def git_heads(path=None):
    """The commit that is checked out and its parents, as `git` reports them; [] without it.

    A merge commit has two parents: on a pull request built as a merge, they are the tips of the
    base branch and of the pull request. testmon.net gets them all, to find the results of runs
    on those commits.

    Unlike git_current_head, this works on a detached HEAD, with packed refs, in a linked
    worktree and for a branch with a slash in its name. The parents are read from the commit
    itself (raw format): CI usually checks out a shallow clone, where `git log` and
    `git rev-parse` show a commit without its parents.
    """
    try:
        result = run(
            ["git", "rev-list", "-n", "1", "--format=raw", "HEAD"],
            cwd=path or None,
            stdout=PIPE,
            stderr=DEVNULL,
            check=True,
            timeout=10,
        )
    except (OSError, CalledProcessError, TimeoutExpired):
        return []
    heads = []
    for line in result.stdout.split(b"\n"):
        if not line:  # the commit's headers end here; its message follows
            break
        key, _, value = line.partition(b" ")
        if key in (b"commit", b"parent"):
            heads.append(value.decode("ascii"))
    return heads


def git_current_head(path=None):
    path = git_path(path)
    if not path:
        return None
    current_branch = git_current_branch(path)
    if not current_branch:
        return None
    git_branch_file = os.path.join(path, "refs", "heads", current_branch)
    try:
        with open(git_branch_file, "r", encoding="utf8") as branch_file:
            head_sha = branch_file.read().strip()
        return head_sha
    except FileNotFoundError:
        pass
    return None
