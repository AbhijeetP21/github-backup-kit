from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backup_app.github_api import GitHubAPI, GitHubAPIError
from backup_app.stars import (
    LISTS_QUERY,
    LIST_ITEMS_QUERY,
    STARS_QUERY,
    StarExportError,
    export_stars,
)


def repo(repo_id: str, name: str, description: str = "desc") -> dict:
    return {
        "id": repo_id,
        "nameWithOwner": name,
        "url": f"https://github.com/{name}",
        "description": description,
        "isPrivate": False,
        "isArchived": False,
        "isFork": False,
        "stargazerCount": 10,
        "updatedAt": "2026-01-01T00:00:00Z",
        "pushedAt": "2026-01-01T00:00:00Z",
        "primaryLanguage": {"name": "Python"},
    }


class FakeAPI:
    def __init__(self, *, repeat_cursor: bool = False) -> None:
        self.repeat_cursor = repeat_cursor
        self.repos = {
            "r1": repo("r1", "owner/useful", "A useful repo"),
            "r2": repo("r2", "owner/ignored", "Ignore me"),
            "r3": repo("r3", "owner/overlap", "Ignore wins"),
            "r4": repo("r4", "owner/unsorted", '<script>alert("x")</script>'),
        }
        self.lists = [
            {"id": "good", "name": "Tools", "slug": "tools", "description": "Good", "isPrivate": False, "items": {"totalCount": 2}},
            {"id": "ignore", "name": "Ignore", "slug": "ignore-list", "description": "Excluded links", "isPrivate": True, "items": {"totalCount": 2}},
        ]
        self.items = {"good": [self.repos["r1"], self.repos["r3"]], "ignore": [self.repos["r2"], self.repos["r3"]]}

    @staticmethod
    def _connection(values: list, cursor: str | None, *, key: str) -> dict:
        if cursor is None and len(values) > 1:
            page, has_next, end = values[:1], True, "next"
        else:
            page, has_next, end = values[1:], False, None
        return {"totalCount": len(values), key: page, "pageInfo": {"hasNextPage": has_next, "endCursor": end}}

    def graphql(self, query: str, **variables):
        cursor = variables.get("cursor")
        if query == LISTS_QUERY:
            connection = self._connection(self.lists, cursor, key="nodes")
            if self.repeat_cursor and cursor:
                connection["pageInfo"] = {"hasNextPage": True, "endCursor": "next"}
            return {"viewer": {"lists": connection}}
        if query == LIST_ITEMS_QUERY:
            list_id = variables["listId"]
            return {"node": {"id": list_id, "items": self._connection(self.items[list_id], cursor, key="nodes")}}
        if query == STARS_QUERY:
            edges = [{"starredAt": "2026-01-01T00:00:00Z", "node": item} for item in self.repos.values()]
            return {"viewer": {"starredRepositories": self._connection(edges, cursor, key="edges")}}
        raise AssertionError("unexpected query")


class StarExportTests(unittest.TestCase):
    def test_default_exports_all_stars_without_an_ignored_list(self):
        with tempfile.TemporaryDirectory() as temporary:
            summary=export_stars(FakeAPI(),Path(temporary))
            self.assertEqual(summary['repository_count'],4)
            self.assertIsNone(summary['ignored_list_id'])

    def test_no_lists_are_required(self):
        api=FakeAPI();api.lists=[]
        with tempfile.TemporaryDirectory() as temporary:
            summary=export_stars(api,Path(temporary))
            self.assertEqual(summary['list_counts'],{'Unsorted':4})

    def test_filters_ignored_overlap_and_creates_unsorted(self):
        with tempfile.TemporaryDirectory() as temporary:
            summary = export_stars(FakeAPI(), Path(temporary), ignored_list_name="Ignore")
            data = json.loads(Path(temporary, "starred_repositories.json").read_text(encoding="utf-8"))
            names = {item["nameWithOwner"] for item in data["repositories"]}
            self.assertEqual(names, {"owner/useful", "owner/unsorted"})
            self.assertEqual(summary["ignored_list_id"], "ignore")
            self.assertEqual(summary["list_counts"], {"Tools": 1, "Unsorted": 1})
            serialized = json.dumps(data)
            self.assertNotIn("owner/ignored", serialized)
            self.assertNotIn("owner/overlap", serialized)
            self.assertNotIn("Ignore wins", serialized)

    def test_html_escapes_repository_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            export_stars(FakeAPI(), Path(temporary), ignored_list_name="Ignore")
            page = Path(temporary, "starred_repositories.html").read_text(encoding="utf-8")
            self.assertNotIn('<script>alert("x")</script>', page)
            self.assertIn("&lt;script&gt;alert", page)

    def test_configured_list_id_survives_rename(self):
        api = FakeAPI()
        api.lists[1]["name"] = "Renamed ignore list"
        with tempfile.TemporaryDirectory() as temporary:
            result = export_stars(api, Path(temporary), ignored_list_id="ignore")
        self.assertEqual(result["ignored_list_id"], "ignore")

    def test_missing_ignored_list_fails_without_outputs(self):
        api = FakeAPI()
        api.lists = api.lists[:1]
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(StarExportError):
                export_stars(api, Path(temporary), ignored_list_name="Ignore")
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_repeated_pagination_cursor_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(StarExportError):
                export_stars(FakeAPI(repeat_cursor=True), Path(temporary))


class GitHubAPITests(unittest.TestCase):
    @patch("backup_app.github_api.subprocess.run")
    def test_paginate_flattens_pages(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = '[[{"id": 1}], [{"id": 2}]]'
        result = GitHubAPI(retries=0).paginate("user/repos")
        self.assertEqual(result, [{"id": 1}, {"id": 2}])
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[:4], ["gh", "api", "--paginate", "--slurp"])

    @patch("backup_app.github_api.subprocess.run")
    def test_graphql_errors_fail_without_leaking_server_message(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = '{"data":{"viewer":null},"errors":[{"message":"secret response"}]}'
        with self.assertRaisesRegex(GitHubAPIError, "one or more errors") as raised:
            GitHubAPI(retries=0).graphql("query { viewer { login } }")
        self.assertNotIn("secret response", str(raised.exception))

    @patch("backup_app.github_api.subprocess.run")
    def test_cli_failure_sanitizes_stderr(self, run):
        run.return_value.returncode = 1
        run.return_value.stdout = ""
        run.return_value.stderr = "token ghp_sensitive was rejected"
        with self.assertRaises(GitHubAPIError) as raised:
            GitHubAPI(retries=0).rest("user")
        self.assertNotIn("ghp_sensitive", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
