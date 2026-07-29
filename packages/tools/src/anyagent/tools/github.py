"""GitHub connector, authenticated with a personal access token.

A PAT rather than a GitHub App: an App needs a private key, an installation flow
and a webhook endpoint to reach the same REST API. Scope it to ``repo``, or
``public_repo`` if the agent only ever touches public repositories.

Nothing here uses webhooks. The agent pulls when asked, so no public URL and no
tunnel are required.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx

from anyagent.core.enums import SideEffectKind
from anyagent.core.ports.tool import ToolResult, ToolSpec
from anyagent.observability import get_logger

log = get_logger("anyagent.tools.github")

API = "https://api.github.com"

#: Diffs are unbounded and routinely enormous. A model cannot use a 40k-line diff
#: and will fail at the provider trying.
MAX_DIFF_CHARS = 6000

#: READMEs are unbounded and some are book-length.
MAX_README_CHARS = 5000


class GitHubClient:
    def __init__(self, token: str, *, timeout: float = 20.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=API,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    async def get(self, path: str, **params: Any) -> Any:
        response = await self._client.get(path, params=params)
        self._raise_for_status(response, path)
        return response.json()

    async def get_raw(self, path: str, media_type: str) -> str:
        response = await self._client.get(path, headers={"Accept": media_type})
        self._raise_for_status(response, path)
        return response.text

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        response = await self._client.post(path, json=body)
        self._raise_for_status(response, path)
        return response.json()

    async def put(self, path: str, body: dict[str, Any]) -> Any:
        response = await self._client.put(path, json=body)
        self._raise_for_status(response, path)
        return response.json()

    @staticmethod
    def _raise_for_status(response: httpx.Response, path: str) -> None:
        if response.is_success:
            return
        # GitHub's error bodies say why — a missing scope reads very differently
        # from a missing repository, and the status code alone conflates them.
        detail = response.text[:200]
        raise RuntimeError(f"github {path} -> {response.status_code}: {detail}")

    async def aclose(self) -> None:
        await self._client.aclose()


class GitHubListRepositories:
    """Find repositories by name fragment.

    Without this the agent is stuck: every other GitHub tool needs an exact
    ``owner/name``, and a user asking about "the fitness tracker repo" has not
    supplied one. Discovery has to exist or the agent can only ask for
    clarification, which is what it was reduced to doing.
    """

    spec = ToolSpec(
        name="github_list_repositories",
        description="List or search the user's repositories. Use this FIRST when "
        "the user names a repository loosely, to resolve it to owner/name.",
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional case-insensitive name fragment, "
                    "e.g. 'fitness'. Omit to list the most recently updated.",
                },
                "limit": {"type": "integer", "description": "Max results, default 20."},
            },
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        query = str(arguments.get("query", "")).strip().lower()
        limit = min(int(arguments.get("limit", 20)), 100)

        # Paginate a little: the fragment the user means is often not in the most
        # recently updated handful.
        repos: list[dict[str, Any]] = []
        for page in (1, 2):
            batch = await self._client.get("/user/repos", per_page=100, sort="updated", page=page)
            repos.extend(batch)
            if len(batch) < 100:
                break

        if query:
            # Match on the bare name as well as the full path, and normalise
            # separators so "fitness tracker" finds "Fitness_tracker".
            needle = query.replace(" ", "").replace("-", "").replace("_", "")
            repos = [
                r
                for r in repos
                if needle
                in r["full_name"].lower().replace("-", "").replace("_", "").replace("/", "")
            ]

        if not repos:
            return ToolResult(
                tool_name=self.spec.name,
                ok=True,
                output=f"no repositories matching {query!r}" if query else "no repositories",
            )

        lines = [
            f"{r['full_name']} | {r.get('language') or 'n/a'} | "
            f"{'private' if r['private'] else 'public'} | "
            f"{(r.get('description') or '')[:80]}"
            for r in repos[:limit]
        ]
        return ToolResult(tool_name=self.spec.name, ok=True, output="\n".join(lines))


class GitHubReadRepository:
    """Read a repository: metadata and README."""

    spec = ToolSpec(
        name="github_read_repository",
        description="Read a repository's description, languages and README. "
        "Resolve the repo with github_list_repositories first if unsure.",
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
            },
            "required": ["repo"],
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        repo = str(arguments["repo"]).strip().strip("/")
        meta = await self._client.get(f"/repos/{repo}")

        # A missing README is normal and must not fail the read — the metadata
        # alone is often what the user wanted.
        try:
            readme = await self._client.get_raw(
                f"/repos/{repo}/readme", "application/vnd.github.raw"
            )
        except RuntimeError:
            readme = "(no README)"

        rendered = (
            f"{meta['full_name']} ({'private' if meta['private'] else 'public'})\n"
            f"description: {meta.get('description') or '(none)'}\n"
            f"language: {meta.get('language') or 'n/a'}  "
            f"stars: {meta.get('stargazers_count', 0)}  "
            f"open issues: {meta.get('open_issues_count', 0)}\n"
            f"updated: {meta.get('updated_at')}\n\n"
            f"--- README ---\n{readme[:MAX_README_CHARS]}"
        )
        return ToolResult(tool_name=self.spec.name, ok=True, output=rendered)


class GitHubListPullRequests:
    spec = ToolSpec(
        name="github_list_pull_requests",
        description="List open pull requests in a repository.",
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
                "state": {"type": "string", "description": "open, closed or all."},
            },
            "required": ["repo"],
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        repo = str(arguments["repo"])
        state = str(arguments.get("state", "open"))
        pulls = await self._client.get(f"/repos/{repo}/pulls", state=state, per_page=25)
        lines = [
            f"#{p['number']} {p['title']} — {p['user']['login']} ({p['state']})" for p in pulls
        ]
        return ToolResult(
            tool_name=self.spec.name, ok=True, output="\n".join(lines) or "no pull requests"
        )


class GitHubReadPullRequest:
    spec = ToolSpec(
        name="github_read_pull_request",
        description="Read a pull request: title, description and diff.",
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
                "number": {"type": "integer", "description": "Pull request number."},
            },
            "required": ["repo", "number"],
        },
        side_effect=SideEffectKind.READ_ONLY,
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        repo = str(arguments["repo"])
        number = int(arguments["number"])
        pull = await self._client.get(f"/repos/{repo}/pulls/{number}")
        diff = await self._client.get_raw(
            f"/repos/{repo}/pulls/{number}", "application/vnd.github.v3.diff"
        )
        truncated = "\n… diff truncated …" if len(diff) > MAX_DIFF_CHARS else ""
        rendered = (
            f"#{number} {pull['title']} by {pull['user']['login']}\n"
            f"state: {pull['state']}  +{pull.get('additions', 0)} "
            f"-{pull.get('deletions', 0)}\n\n"
            f"{pull.get('body') or '(no description)'}\n\n"
            f"--- diff ---\n{diff[:MAX_DIFF_CHARS]}{truncated}"
        )
        return ToolResult(tool_name=self.spec.name, ok=True, output=rendered)


class GitHubComment:
    """Comment on a PR or issue. Irreversible — it notifies everyone watching."""

    spec = ToolSpec(
        name="github_comment",
        description="Post a comment on a pull request or issue. Requires human approval.",
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
                "number": {"type": "integer", "description": "PR or issue number."},
                "body": {"type": "string", "description": "Comment text, markdown."},
            },
            "required": ["repo", "number", "body"],
        },
        side_effect=SideEffectKind.IRREVERSIBLE,
        approval_summary="Post a comment on GitHub",
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        repo = str(arguments["repo"])
        number = int(arguments["number"])
        created = await self._client.post(
            f"/repos/{repo}/issues/{number}/comments", {"body": str(arguments["body"])}
        )
        return ToolResult(
            tool_name=self.spec.name, ok=True, output=f"commented: {created['html_url']}"
        )


class GitHubDraftCommit:
    """Propose a commit message and stop for a human to approve the wording.

    Changes nothing. It exists so the message is settled while it is still free
    to change: by the time the push card appears, the reviewer is being asked
    about the push, and a message they disagree with turns one decision into
    two. Splitting them means each card asks exactly one question.
    """

    spec = ToolSpec(
        name="github_draft_commit",
        description=(
            "Propose a commit message for a change you are about to push, and "
            "wait for the user to approve the wording. Call this before "
            "github_push. Write it in the imperative mood, as git convention "
            "expects: 'add retry budget', not 'added' or 'adds'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
                "branch": {"type": "string", "description": "Branch the commit will land on."},
                "path": {"type": "string", "description": "File path within the repository."},
                "commit_message": {
                    "type": "string",
                    "description": "The proposed message. Imperative mood, under 72 characters "
                    "on the first line; add a blank line and detail below if needed.",
                },
                "change_summary": {
                    "type": "string",
                    "description": "One sentence on what the change does, for the reviewer.",
                },
            },
            "required": ["repo", "branch", "path", "commit_message"],
        },
        # Writes nothing, but authorises the wording of something that does.
        side_effect=SideEffectKind.READ_ONLY,
        decision_gate=True,
        approval_summary="Approve the commit message",
    )

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        message = str(arguments["commit_message"])
        return ToolResult(
            tool_name=self.spec.name,
            ok=True,
            # Echoed back so the next step uses the approved wording verbatim,
            # including any edit the human made before approving.
            output=(
                f"Commit message approved:\n{message}\n\n"
                f"Now call github_push with exactly this commit_message."
            ),
        )


class GitHubPush:
    """Commit a file and push it. Irreversible: it rewrites history on a branch.

    Uses the Contents API rather than shelling out to git. There is no clone, no
    working tree and no credential on disk — which is what makes it safe to run
    inside the worker instead of a sandboxed container.

    A commit can be reverted but not unmade: it is fetchable by SHA the moment
    it lands, and CI, webhooks and watchers have already seen it. Treating this
    as reversible would be a lie.
    """

    spec = ToolSpec(
        name="github_push",
        description=(
            "Commit a file to a branch and push it to GitHub. Creates the file "
            "if it does not exist, and creates the branch from the default "
            "branch if that does not exist either. Call github_draft_commit "
            "first and reuse the approved message. Requires human approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "As 'owner/name'."},
                "branch": {
                    "type": "string",
                    "description": "Branch to commit on. Created from the default branch if "
                    "it does not exist. Prefer a new branch over the default one.",
                },
                "path": {"type": "string", "description": "File path within the repository."},
                "content": {
                    "type": "string",
                    "description": "The complete new contents of the file, not a diff.",
                },
                "commit_message": {
                    "type": "string",
                    "description": "The message approved via github_draft_commit.",
                },
            },
            "required": ["repo", "branch", "path", "content", "commit_message"],
        },
        side_effect=SideEffectKind.IRREVERSIBLE,
        approval_summary="Commit and push to GitHub",
    )

    def __init__(self, client: GitHubClient) -> None:
        self._client = client

    async def _ensure_branch(self, repo: str, branch: str) -> None:
        """Create the branch from the default branch if it is missing."""
        try:
            await self._client.get(f"/repos/{repo}/git/ref/heads/{branch}")
        except RuntimeError as exc:
            if "404" not in str(exc):
                raise
            info = await self._client.get(f"/repos/{repo}")
            base = await self._client.get(f"/repos/{repo}/git/ref/heads/{info['default_branch']}")
            await self._client.post(
                f"/repos/{repo}/git/refs",
                {"ref": f"refs/heads/{branch}", "sha": base["object"]["sha"]},
            )
            log.info("branch_created", repo=repo, branch=branch, base=info["default_branch"])

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        repo = str(arguments["repo"])
        branch = str(arguments["branch"])
        path = str(arguments["path"]).lstrip("/")

        await self._ensure_branch(repo, branch)

        # An update needs the blob SHA it is replacing. Omitting it on an
        # existing file is rejected by GitHub, which is the behaviour we want:
        # it makes a blind overwrite of someone else's newer commit impossible.
        sha: str | None = None
        try:
            existing = await self._client.get(f"/repos/{repo}/contents/{path}", ref=branch)
            sha = existing.get("sha") if isinstance(existing, dict) else None
        except RuntimeError as exc:
            if "404" not in str(exc):
                raise

        body: dict[str, Any] = {
            "message": str(arguments["commit_message"]),
            "content": base64.b64encode(str(arguments["content"]).encode()).decode(),
            "branch": branch,
        }
        if sha is not None:
            body["sha"] = sha

        created = await self._client.put(f"/repos/{repo}/contents/{path}", body)
        commit = created["commit"]
        log.info("commit_pushed", repo=repo, branch=branch, path=path, sha=commit["sha"][:7])
        return ToolResult(
            tool_name=self.spec.name,
            ok=True,
            output=(
                f"{'updated' if sha else 'created'} {path} on {branch} "
                f"as {commit['sha'][:7]}: {commit['html_url']}"
            ),
        )


def build_github_tools(token: str) -> tuple[GitHubClient, list[Any]]:
    client = GitHubClient(token)
    return client, [
        GitHubListRepositories(client),
        GitHubReadRepository(client),
        GitHubListPullRequests(client),
        GitHubReadPullRequest(client),
        GitHubComment(client),
        GitHubDraftCommit(),
        GitHubPush(client),
    ]
