"""Committing and pushing to GitHub.

Two properties matter here and neither is about happy-path plumbing:

1. **Both gates hold.** The commit message is approved separately from the push,
   and neither can be reached without an approval naming that exact call.
2. **Approving the message is not approving the push.** They are different
   decisions, and the agent must not be able to treat the first as the second.
"""

from __future__ import annotations

from typing import Any

import pytest

from anyagent.agents.registry import DECISION_TOOLS, OPERATOR_SPEC, READ_TOOLS, WRITE_TOOLS
from anyagent.core.ids import new_run_id
from anyagent.core.ports.tool import ApprovalRequired, ToolContext
from anyagent.tools.github import GitHubDraftCommit, GitHubPush
from anyagent.tools.registry import ToolRegistry

#: CI selects by marker. An unmarked test is silently skipped there while
#: passing locally, which is worse than one that fails.
pytestmark = pytest.mark.unit


class FakeGitHub:
    """Replays GitHub's REST surface for the paths the push tool touches."""

    def __init__(self, *, branch_exists: bool = True, file_exists: bool = True) -> None:
        self.branch_exists = branch_exists
        self.file_exists = file_exists
        self.puts: list[tuple[str, dict[str, Any]]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def get(self, path: str, **params: Any) -> Any:
        del params
        if "/git/ref/heads/" in path:
            if path.endswith("/main"):
                return {"object": {"sha": "base-sha"}}
            if not self.branch_exists:
                raise RuntimeError(f"github {path} -> 404: Not Found")
            return {"object": {"sha": "branch-sha"}}
        if "/contents/" in path:
            if not self.file_exists:
                raise RuntimeError(f"github {path} -> 404: Not Found")
            return {"sha": "blob-sha"}
        return {"default_branch": "main"}

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        self.posts.append((path, body))
        return {}

    async def put(self, path: str, body: dict[str, Any]) -> Any:
        self.puts.append((path, body))
        return {
            "commit": {
                "sha": "abcdef1234567890",
                "html_url": "https://github.com/o/r/commit/abcdef1",
            }
        }


PUSH_ARGS = {
    "repo": "o/r",
    "branch": "feature",
    "path": "README.md",
    "content": "hello",
    "commit_message": "add a greeting",
}


@pytest.mark.asyncio
async def test_pushing_an_existing_file_sends_its_blob_sha() -> None:
    api = FakeGitHub()
    result = await GitHubPush(api).execute(dict(PUSH_ARGS))  # type: ignore[arg-type]

    assert result.ok
    _, body = api.puts[0]
    # Without the SHA, GitHub would reject the update — and if it did not, this
    # would blindly overwrite whatever landed since the agent last read the file.
    assert body["sha"] == "blob-sha"
    assert body["branch"] == "feature"


@pytest.mark.asyncio
async def test_creating_a_new_file_sends_no_sha() -> None:
    api = FakeGitHub(file_exists=False)
    result = await GitHubPush(api).execute(dict(PUSH_ARGS))  # type: ignore[arg-type]

    assert result.ok
    _, body = api.puts[0]
    # Supplying a SHA for a file that does not exist is an error, not a no-op.
    assert "sha" not in body


@pytest.mark.asyncio
async def test_a_missing_branch_is_created_from_the_default_branch() -> None:
    api = FakeGitHub(branch_exists=False)
    await GitHubPush(api).execute(dict(PUSH_ARGS))  # type: ignore[arg-type]

    path, body = api.posts[0]
    assert path == "/repos/o/r/git/refs"
    assert body == {"ref": "refs/heads/feature", "sha": "base-sha"}


@pytest.mark.asyncio
async def test_the_content_is_sent_base64_encoded() -> None:
    api = FakeGitHub()
    await GitHubPush(api).execute({**PUSH_ARGS, "content": "line one\nline two"})  # type: ignore[arg-type]

    import base64

    _, body = api.puts[0]
    assert base64.b64decode(body["content"]).decode() == "line one\nline two"


# ---------------------------------------------------------------------- #
# The gates
# ---------------------------------------------------------------------- #


def _registry() -> ToolRegistry:
    return ToolRegistry([GitHubDraftCommit(), GitHubPush(FakeGitHub())])  # type: ignore[arg-type]


def _context(**kwargs: Any) -> ToolContext:
    return ToolContext(
        run_id=new_run_id(),
        node_id=OPERATOR_SPEC.key,
        allowed_tools=frozenset({"github_draft_commit", "github_push"}),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_pushing_without_an_approval_is_refused() -> None:
    with pytest.raises(ApprovalRequired) as caught:
        await _registry().invoke("github_push", dict(PUSH_ARGS), _context())

    assert caught.value.tool_name == "github_push"


@pytest.mark.asyncio
async def test_drafting_a_commit_message_is_also_gated() -> None:
    draft = {"repo": "o/r", "branch": "feature", "path": "README.md", "commit_message": "add x"}

    # It writes nothing, so nothing forces this gate except the deliberate
    # decision that the wording is a decision worth reviewing on its own.
    with pytest.raises(ApprovalRequired):
        await _registry().invoke("github_draft_commit", draft, _context())


@pytest.mark.asyncio
async def test_approving_the_message_does_not_authorise_the_push() -> None:
    approved_draft = {
        "tool": "github_draft_commit",
        "arguments": {
            "repo": "o/r",
            "branch": "feature",
            "path": "README.md",
            "commit_message": "add a greeting",
        },
    }

    # The whole point of two gates: the human has agreed to the wording, and has
    # not yet agreed to anything landing on the branch.
    with pytest.raises(ApprovalRequired):
        await _registry().invoke(
            "github_push", dict(PUSH_ARGS), _context(approved_action=approved_draft)
        )


@pytest.mark.asyncio
async def test_an_approval_for_one_message_does_not_cover_a_different_one() -> None:
    approved = {"tool": "github_push", "arguments": dict(PUSH_ARGS)}
    tampered = {**PUSH_ARGS, "commit_message": "something the user never saw"}

    with pytest.raises(ApprovalRequired):
        await _registry().invoke("github_push", tampered, _context(approved_action=approved))


@pytest.mark.asyncio
async def test_the_exact_approved_push_goes_through() -> None:
    approved = {"tool": "github_push", "arguments": dict(PUSH_ARGS)}

    result = await _registry().invoke(
        "github_push", dict(PUSH_ARGS), _context(approved_action=approved)
    )

    assert result.ok
    assert "abcdef1" in result.output


# ---------------------------------------------------------------------- #
# Containment
# ---------------------------------------------------------------------- #


def test_only_the_operator_can_push() -> None:
    from anyagent.agents.registry import RESEARCHER_SPEC, VALIDATOR_SPEC

    assert "github_push" in OPERATOR_SPEC.tools
    # The researcher reads attacker-controlled text. A push tool in its hands is
    # a remote code-write primitive driven by whatever an email says.
    assert "github_push" not in RESEARCHER_SPEC.tools
    assert "github_push" not in VALIDATOR_SPEC.tools
    assert "github_push" not in READ_TOOLS


def test_drafting_a_message_does_not_count_as_having_acted() -> None:
    # If it did, an operator could draft a commit message, stop, and be treated
    # as having pushed — reporting success with nothing on the branch.
    assert DECISION_TOOLS.isdisjoint(OPERATOR_SPEC.act_tools)
    assert "github_push" in WRITE_TOOLS
