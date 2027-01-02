# pylint: disable=unused-argument
from testmon.common import get_system_packages, git_current_branch, git_current_head

pytest_plugins = ("pytester",)


class TestMisc:
    def test_get_system_packages(self, monkeypatch):
        monkeypatch.setattr(
            "testmon.common.get_system_packages_raw", lambda: [("a", "1.2.3")]
        )
        assert get_system_packages() == "a 1.2.3"

    def test_get_system_packages_ignore(self):
        assert "pytest " not in get_system_packages(ignore={"pytest"})

    def test_git_current_branch_with_slashes(self, tmp_path):
        branch = "feature/team/foo"
        ref_file = tmp_path / ".git" / "refs" / "heads" / branch
        ref_file.parent.mkdir(parents=True)
        ref_file.write_text("abc123\n")
        (tmp_path / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")

        assert git_current_branch(str(tmp_path)) == branch
        assert git_current_head(str(tmp_path)) == "abc123"
