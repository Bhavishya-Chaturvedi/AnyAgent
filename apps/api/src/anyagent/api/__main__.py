"""Entry point: `python -m anyagent.api`."""

from __future__ import annotations

import uvicorn

from anyagent.core.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "anyagent.api.app:create_app",
        factory=True,
        host="0.0.0.0",  # noqa: S104 — bound inside a container, published by compose
        port=8000,
        reload=settings.is_local,
        # Logging is configured by create_app; uvicorn's own config would install
        # a second set of handlers and duplicate every line.
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
