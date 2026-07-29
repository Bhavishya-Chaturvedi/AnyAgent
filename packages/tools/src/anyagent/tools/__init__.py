"""Tool registry and the Slack, Gmail and GitHub connectors.

Connectors are wired from static tokens in configuration. A connector with no
token is simply absent from the registry rather than registered and failing at
call time — the model is only ever offered tools that can actually work, so a
refusal always means something.
"""

from anyagent.tools.github import GitHubClient, build_github_tools
from anyagent.tools.gmail import build_gmail_tools
from anyagent.tools.registry import ToolRegistry, parse_arguments
from anyagent.tools.slack import SlackClient, build_slack_tools

__all__ = [
    "GitHubClient",
    "SlackClient",
    "ToolRegistry",
    "build_github_tools",
    "build_gmail_tools",
    "build_registry",
    "build_slack_tools",
    "parse_arguments",
]


def build_registry(
    *,
    slack_bot_token: str = "",
    gmail_address: str = "",
    gmail_app_password: str = "",
    github_token: str = "",
) -> tuple[ToolRegistry, list[object]]:
    """Assemble the registry from whatever credentials are configured.

    Returns the registry and the clients that own connection pools, so the
    composition root can close them on shutdown. Leaking those keeps sockets open
    across a worker restart.
    """
    registry = ToolRegistry()
    closeables: list[object] = []

    if slack_bot_token:
        slack_client, slack_tools = build_slack_tools(slack_bot_token)
        closeables.append(slack_client)
        for tool in slack_tools:
            registry.register(tool)

    if gmail_address and gmail_app_password:
        for tool in build_gmail_tools(gmail_address, gmail_app_password):
            registry.register(tool)

    if github_token:
        github_client, github_tools = build_github_tools(github_token)
        closeables.append(github_client)
        for tool in github_tools:
            registry.register(tool)

    return registry, closeables
