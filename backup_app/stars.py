"""Export GitHub starred repositories while preserving user list membership."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Protocol


DEFAULT_IGNORED_LIST = None


class StarExportError(RuntimeError):
    """The filtered star export could not be proven complete."""


class GraphQLClient(Protocol):
    def graphql(self, query: str, **variables: Any) -> dict[str, Any]: ...


LISTS_QUERY = """
query BackupUserLists($cursor: String) {
  viewer {
    lists(first: 100, after: $cursor) {
      totalCount
      nodes { id name slug description isPrivate items { totalCount } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

LIST_ITEMS_QUERY = """
query BackupUserListItems($listId: ID!, $cursor: String) {
  node(id: $listId) {
    ... on UserList {
      id
      items(first: 100, after: $cursor) {
        totalCount
        nodes {
          ... on Repository {
            id nameWithOwner url description isPrivate isArchived isFork
            stargazerCount updatedAt pushedAt primaryLanguage { name }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

STARS_QUERY = """
query BackupStars($cursor: String) {
  viewer {
    starredRepositories(first: 100, after: $cursor) {
      totalCount
      edges {
        starredAt
        node {
          id nameWithOwner url description isPrivate isArchived isFork
          stargazerCount updatedAt pushedAt primaryLanguage { name }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def _connection_page(connection: Any, *, label: str, node_key: str) -> tuple[list[Any], int, str | None]:
    if not isinstance(connection, dict):
        raise StarExportError(f"{label} connection was missing")
    values = connection.get(node_key)
    page_info = connection.get("pageInfo")
    total = connection.get("totalCount")
    if not isinstance(values, list) or not isinstance(page_info, dict) or not isinstance(total, int):
        raise StarExportError(f"{label} connection was incomplete")
    has_next = page_info.get("hasNextPage")
    cursor = page_info.get("endCursor")
    if not isinstance(has_next, bool):
        raise StarExportError(f"{label} page information was incomplete")
    if has_next and (not isinstance(cursor, str) or not cursor):
        raise StarExportError(f"{label} reported another page without a cursor")
    return values, total, cursor if has_next else None


def _collect_lists(api: GraphQLClient) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    expected: int | None = None
    while True:
        data = api.graphql(LISTS_QUERY, cursor=cursor)
        try:
            connection = data["viewer"]["lists"]
        except (KeyError, TypeError):
            raise StarExportError("User-list response was incomplete") from None
        nodes, page_total, next_cursor = _connection_page(
            connection, label="User lists", node_key="nodes"
        )
        expected = page_total if expected is None else expected
        if page_total != expected:
            raise StarExportError("User-list total changed during export")
        for node in nodes:
            if not isinstance(node, dict) or not all(
                isinstance(node.get(field), str) and node[field]
                for field in ("id", "name", "slug")
            ):
                raise StarExportError("A user list was incomplete")
            result.append(node)
        if next_cursor is None:
            break
        if next_cursor in seen_cursors:
            raise StarExportError("User-list pagination repeated a cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if expected != len(result):
        raise StarExportError("User-list pagination did not return the advertised count")
    if len({item["id"] for item in result}) != len(result):
        raise StarExportError("User-list pagination returned duplicate lists")
    return result


def _collect_list_items(api: GraphQLClient, list_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    expected: int | None = None
    while True:
        data = api.graphql(LIST_ITEMS_QUERY, listId=list_id, cursor=cursor)
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(node, dict) or node.get("id") != list_id:
            raise StarExportError("A user list disappeared or became inaccessible")
        values, page_total, next_cursor = _connection_page(
            node.get("items"), label="User-list items", node_key="nodes"
        )
        expected = page_total if expected is None else expected
        if page_total != expected:
            raise StarExportError("User-list item count changed during export")
        for repo in values:
            if not isinstance(repo, dict) or not repo.get("id") or not repo.get("nameWithOwner"):
                raise StarExportError("A user-list item was not a complete repository")
            result.append(repo)
        if next_cursor is None:
            break
        if next_cursor in seen_cursors:
            raise StarExportError("User-list pagination repeated a cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if expected != len(result):
        raise StarExportError("User-list pagination did not return the advertised item count")
    if len({repo["id"] for repo in result}) != len(result):
        raise StarExportError("A user list returned duplicate repositories")
    return result


def _collect_stars(api: GraphQLClient) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    seen_cursors: set[str] = set()
    expected: int | None = None
    while True:
        data = api.graphql(STARS_QUERY, cursor=cursor)
        try:
            connection = data["viewer"]["starredRepositories"]
        except (KeyError, TypeError):
            raise StarExportError("Starred-repository response was incomplete") from None
        edges, page_total, next_cursor = _connection_page(
            connection, label="Starred repositories", node_key="edges"
        )
        expected = page_total if expected is None else expected
        if page_total != expected:
            raise StarExportError("Starred-repository total changed during export")
        for edge in edges:
            repo = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(repo, dict) or not repo.get("id") or not repo.get("nameWithOwner"):
                raise StarExportError("A starred repository was incomplete")
            if repo["id"] in result:
                raise StarExportError("Star pagination returned a duplicate repository")
            copied = dict(repo)
            copied["starredAt"] = edge.get("starredAt")
            result[copied["id"]] = copied
        if next_cursor is None:
            break
        if next_cursor in seen_cursors:
            raise StarExportError("Star pagination repeated a cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if expected != len(result):
        raise StarExportError("Star pagination did not return the advertised count")
    return result


def _repo_for_output(repo: dict[str, Any], memberships: list[dict[str, str]]) -> dict[str, Any]:
    language = repo.get("primaryLanguage")
    return {
        "id": repo["id"],
        "nameWithOwner": repo["nameWithOwner"],
        "url": repo.get("url"),
        "description": repo.get("description"),
        "starredAt": repo.get("starredAt"),
        "isPrivate": bool(repo.get("isPrivate")),
        "isArchived": bool(repo.get("isArchived")),
        "isFork": bool(repo.get("isFork")),
        "stargazerCount": repo.get("stargazerCount"),
        "updatedAt": repo.get("updatedAt"),
        "pushedAt": repo.get("pushedAt"),
        "primaryLanguage": language.get("name") if isinstance(language, dict) else None,
        "lists": memberships,
    }


def _render_html(payload: dict[str, Any]) -> str:
    buttons = []
    for user_list in payload["lists"]:
        name = html.escape(user_list["name"])
        list_id = html.escape(user_list["id"], quote=True)
        buttons.append(f'<button type="button" data-list="{list_id}">{name} ({user_list["count"]})</button>')
    cards = []
    for repo in payload["repositories"]:
        labels = ", ".join(item["name"] for item in repo["lists"])
        search = " ".join(
            filter(None, (repo["nameWithOwner"], repo.get("description"), labels, repo.get("primaryLanguage")))
        ).lower()
        list_ids = " ".join(item["id"] for item in repo["lists"])
        description = html.escape(repo.get("description") or "No description")
        language = html.escape(repo.get("primaryLanguage") or "")
        cards.append(
            '<article class="repo" '
            f'data-lists="{html.escape(list_ids, quote=True)}" '
            f'data-search="{html.escape(search, quote=True)}">'
            f'<h2><a href="{html.escape(repo.get("url") or "#", quote=True)}">'
            f'{html.escape(repo["nameWithOwner"])}</a></h2>'
            f'<p>{description}</p><small>{html.escape(labels)}'
            f'{(" · " + language) if language else ""}</small></article>'
        )
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GitHub starred repositories</title><style>
:root{color-scheme:light dark;font:16px system-ui;--accent:#2f81f7}body{max-width:1100px;margin:auto;padding:2rem}input{width:100%%;box-sizing:border-box;padding:.8rem;margin:1rem 0}nav{display:flex;gap:.5rem;flex-wrap:wrap}button{padding:.5rem .75rem}.repo{border:1px solid #8886;border-radius:.7rem;padding:1rem;margin:.75rem 0}.repo h2{margin:0;font-size:1.1rem}.repo p{margin:.5rem 0}.hidden{display:none}a{color:var(--accent)}</style></head>
<body><h1>GitHub starred repositories</h1><p>Generated: %s · %d repositories</p>
<input id="search" type="search" placeholder="Search repositories, descriptions, lists, or languages">
<nav><button type="button" data-list="">All (%d)</button>%s</nav><main>%s</main>
<script>const q=document.querySelector('#search'),buttons=[...document.querySelectorAll('button[data-list]')],cards=[...document.querySelectorAll('.repo')];let selected='';function update(){const s=q.value.toLowerCase();for(const c of cards){const inList=!selected||c.dataset.lists.split(' ').includes(selected);c.classList.toggle('hidden',!inList||!c.dataset.search.includes(s));}}q.addEventListener('input',update);for(const b of buttons)b.addEventListener('click',()=>{selected=b.dataset.list;update();});</script></body></html>""" % (
        html.escape(payload["generatedAt"]),
        len(payload["repositories"]),
        len(payload["repositories"]),
        "".join(buttons),
        "".join(cards),
    )


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def export_stars(
    api: GraphQLClient,
    output_dir: Path,
    ignored_list_name: str = DEFAULT_IGNORED_LIST,
    ignored_list_id: str | None = None,
) -> dict[str, Any]:
    """Create filtered JSON and HTML star catalogs and return a small summary."""
    lists = _collect_lists(api)
    if ignored_list_id:
        ignored_matches = [item for item in lists if item["id"] == ignored_list_id]
        if len(ignored_matches) != 1:
            raise StarExportError("Configured ignored list ID was not accessible")
    elif ignored_list_name:
        ignored_matches = [item for item in lists if item["name"] == ignored_list_name]
        if len(ignored_matches) != 1:
            raise StarExportError("Ignored list name did not resolve to exactly one list")
    else:
        ignored_matches=[]
    ignored = ignored_matches[0] if ignored_matches else None

    memberships: dict[str, list[dict[str, str]]] = {}
    ignored_repo_ids: set[str] = set()
    included_lists: list[dict[str, Any]] = []
    for user_list in lists:
        repositories = _collect_list_items(api, user_list["id"])
        ids = {repo["id"] for repo in repositories}
        advertised = user_list.get("items", {}).get("totalCount")
        if not isinstance(advertised, int) or advertised != len(repositories):
            raise StarExportError("List item total did not match the list summary")
        if ignored and user_list["id"] == ignored["id"]:
            ignored_repo_ids = ids
            continue
        descriptor = {"id": user_list["id"], "name": user_list["name"]}
        for repo_id in ids:
            memberships.setdefault(repo_id, []).append(descriptor)
        included_lists.append(
            {
                "id": user_list["id"],
                "name": user_list["name"],
                "slug": user_list["slug"],
                "description": user_list.get("description"),
                "isPrivate": bool(user_list.get("isPrivate")),
                "count": 0,
            }
        )

    stars = _collect_stars(api)
    unknown_members = set(memberships) - set(stars)
    if unknown_members:
        raise StarExportError("A list contained repositories absent from the star export")
    filtered_ids = set(stars) - ignored_repo_ids
    unsorted_id = "__unsorted__"
    unsorted_count = 0
    output_repositories: list[dict[str, Any]] = []
    list_counts: dict[str, int] = {item["id"]: 0 for item in included_lists}
    for repo_id in sorted(filtered_ids, key=lambda item: stars[item]["nameWithOwner"].casefold()):
        repo_memberships = sorted(memberships.get(repo_id, []), key=lambda item: item["name"].casefold())
        if not repo_memberships:
            repo_memberships = [{"id": unsorted_id, "name": "Unsorted"}]
            unsorted_count += 1
        for item in repo_memberships:
            if item["id"] != unsorted_id:
                list_counts[item["id"]] += 1
        output_repositories.append(_repo_for_output(stars[repo_id], repo_memberships))

    for user_list in included_lists:
        user_list["count"] = list_counts[user_list["id"]]
    included_lists.append(
        {
            "id": unsorted_id,
            "name": "Unsorted",
            "slug": "unsorted",
            "description": "Starred repositories not assigned to an included GitHub list.",
            "isPrivate": True,
            "count": unsorted_count,
        }
    )
    included_lists.sort(key=lambda item: (item["id"] == unsorted_id, item["name"].casefold()))

    payload = {
        "schemaVersion": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "repositories": output_repositories,
        "lists": included_lists,
    }
    output_dir = Path(output_dir)
    _atomic_write(
        output_dir / "starred_repositories.json",
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
    )
    _atomic_write(output_dir / "starred_repositories.html", _render_html(payload))
    return {
        "ignored_list_id": ignored["id"] if ignored else None,
        "repository_count": len(output_repositories),
        "excluded_repository_count": len(set(stars) & ignored_repo_ids),
        "list_counts": {item["name"]: item["count"] for item in included_lists},
        "json_path": str(output_dir / "starred_repositories.json"),
        "html_path": str(output_dir / "starred_repositories.html"),
    }
