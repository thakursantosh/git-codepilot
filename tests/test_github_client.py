import pytest

from src.codepilot.github_client import GitHubError, LangChainGitHub


class FakeWrapper:
    def __init__(self, reply):
        self.reply = reply

    def create_branch(self, name):
        return self.reply(name)


def gateway(reply) -> LangChainGitHub:
    gw = LangChainGitHub.__new__(LangChainGitHub)       # skip __init__: no GitHub credentials needed
    gw.wrapper = FakeWrapper(reply)
    return gw


def test_branch_name_containing_error_is_not_a_failure():
    name = "codepilot/issue-5-getting-error-in-playground-py-when-empt"
    ok = lambda n: f"Branch '{n}' created successfully, and set as current active branch."
    assert gateway(ok).create_branch(name) == name


def test_returns_renamed_branch_when_it_already_existed():
    ok_v1 = lambda n: f"Branch '{n}_v1' created successfully, and set as current active branch."
    assert gateway(ok_v1).create_branch("codepilot/issue-5-x") == "codepilot/issue-5-x_v1"


def test_real_failure_raises():
    fail = lambda n: f"Unable to create branch. At least 1000 branches exist with named derived from `{n}`"
    with pytest.raises(GitHubError):
        gateway(fail).create_branch("codepilot/issue-5-x")
