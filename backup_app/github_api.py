"""Small, non-interactive GitHub CLI API client.

Authentication is deliberately delegated to ``gh``.  Tokens are never passed on
the command line or included in exceptions produced by this module.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any


class GitHubAPIError(RuntimeError):
    """An authenticated GitHub API request failed or returned invalid data."""


class GitHubAPI:
    def __init__(
        self,
        gh_path: str = "gh",
        *,
        timeout: int = 120,
        retries: int = 2,
        retry_delay: float = 1.0,
    ) -> None:
        self.gh_path = gh_path
        self.timeout = timeout
        self.retries = retries
        self.retry_delay = retry_delay

    def _run(self, arguments: list[str]) -> Any:
        command = [self.gh_path, "api", *arguments]
        environment = os.environ.copy()
        environment["GH_PROMPT_DISABLED"] = "1"
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment["GH_HOST"] = "github.com"

        for attempt in range(self.retries + 1):
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout,
                    check=False,
                    env=environment,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                if attempt < self.retries:
                    time.sleep(self.retry_delay * (2**attempt))
                    continue
                kind = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else "could not start"
                raise GitHubAPIError(f"GitHub CLI request {kind}") from None

            if result.returncode == 0:
                try:
                    return json.loads(result.stdout)
                except (json.JSONDecodeError, TypeError):
                    raise GitHubAPIError("GitHub CLI returned invalid JSON") from None

            if attempt < self.retries and self._is_transient_failure(result.stderr):
                time.sleep(self.retry_delay * (2**attempt))
                continue
            # stderr can contain URLs, headers, or server-provided content.  Do
            # not propagate it into logs or exceptions.
            raise GitHubAPIError(
                f"GitHub CLI request failed with exit code {result.returncode}"
            )

        raise AssertionError("retry loop exited unexpectedly")

    @staticmethod
    def _is_transient_failure(stderr: str) -> bool:
        message = stderr.casefold()
        return any(
            marker in message
            for marker in (
                "rate limit",
                "secondary rate",
                "abuse detection",
                "http 429",
                "http 502",
                "http 503",
                "http 504",
                "temporarily unavailable",
                "connection reset",
                "timeout",
                "timed out",
            )
        )

    def rest(self, path: str) -> Any:
        """Return one parsed REST response."""
        if not path or path.startswith("-"):
            raise ValueError("REST path must be a non-empty API path")
        return self._run([path])

    def paginate(self, path: str) -> list[Any]:
        """Return every item from a paginated REST list endpoint."""
        if not path or path.startswith("-"):
            raise ValueError("REST path must be a non-empty API path")
        pages = self._run(["--paginate", "--slurp", path])
        if not isinstance(pages, list):
            raise GitHubAPIError("Paginated REST response was not a list of pages")
        items: list[Any] = []
        for page in pages:
            if not isinstance(page, list):
                raise GitHubAPIError("Paginated REST endpoint returned a non-list page")
            items.extend(page)
        return items

    def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        """Run GraphQL and return ``data``; any GraphQL error fails closed."""
        arguments = ["graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            if value is None:
                continue
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            else:
                rendered = str(value)
            arguments.extend(["-F", f"{name}={rendered}"])
        response = self._run(arguments)
        if not isinstance(response, dict):
            raise GitHubAPIError("GraphQL response was not an object")
        if response.get("errors"):
            raise GitHubAPIError("GraphQL returned one or more errors")
        data = response.get("data")
        if not isinstance(data, dict):
            raise GitHubAPIError("GraphQL response did not contain data")
        return data

    def identity(self) -> dict[str, Any]:
        """Return the authenticated GitHub user's REST profile."""
        profile = self.rest("user")
        if not isinstance(profile, dict) or not profile.get("login"):
            raise GitHubAPIError("Authenticated GitHub identity was incomplete")
        return profile
