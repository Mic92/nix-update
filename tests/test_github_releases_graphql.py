from __future__ import annotations

import json
import unittest.mock
from email.message import Message
from http import HTTPStatus
from http.client import IncompleteRead
from io import BytesIO
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from nix_update.version.github import fetch_github_versions_from_releases

if TYPE_CHECKING:
    from typing import Self
    from urllib.request import Request

    from nix_update.version.version import Version

RELEASES = [{"tagName": f"v{n}", "isPrerelease": n % 3 == 0} for n in range(250, 0, -1)]
SMALL_RELEASES = [
    {"tagName": "v1.2.3", "isPrerelease": False},
    {"tagName": "v1.2.4-rc.1", "isPrerelease": True},
]


@pytest.fixture
def github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")


@pytest.fixture
def no_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


@pytest.fixture
def empty_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "")


class IncompleteResponse:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self) -> bytes:
        partial = b""
        raise IncompleteRead(partial)


class FakeGitHub:
    """Serve releases over GraphQL and REST from the same dataset."""

    def __init__(
        self,
        releases: list[dict[str, object]],
        *,
        graphql_mode: str = "ok",
    ) -> None:
        self.releases = releases
        self.graphql_mode = graphql_mode
        self.requests: list[dict[str, object]] = []

    def urlopen(
        self, req: Request, timeout: float | None = None
    ) -> BytesIO | IncompleteResponse:
        del timeout  # Unused in test
        self.requests.append(
            {
                "method": req.get_method(),
                "url": req.get_full_url(),
                "headers": dict(req.header_items()),
                "body": req.data,
            }
        )
        parsed = urlparse(req.get_full_url())
        if parsed.path.endswith("/graphql"):
            return self.graphql(req)
        query = parse_qs(parsed.query)
        per_page = int(query["per_page"][0])
        page = int(query["page"][0])
        start = (page - 1) * per_page
        rest = [
            {"tag_name": node["tagName"], "prerelease": node["isPrerelease"]}
            for node in self.releases[start : start + per_page]
        ]
        return BytesIO(json.dumps(rest).encode())

    def graphql(self, req: Request) -> BytesIO | IncompleteResponse:
        if self.graphql_mode == "errors":
            body = {"errors": [{"message": "Something went wrong"}]}
            return BytesIO(json.dumps(body).encode())
        if self.graphql_mode == "malformed":
            return BytesIO(b"not-json")
        if self.graphql_mode == "incomplete":
            return IncompleteResponse()
        if self.graphql_mode in {"http403", "http404"}:
            code = (
                HTTPStatus.FORBIDDEN
                if self.graphql_mode == "http403"
                else HTTPStatus.NOT_FOUND
            )
            raise HTTPError(req.full_url, code, "error", Message(), None)
        if self.graphql_mode == "fail_second":
            variables = json.loads(req.data or b"{}").get("variables", {})
            if variables.get("after") is not None:
                code = HTTPStatus.INTERNAL_SERVER_ERROR
                raise HTTPError(req.full_url, code, "error", Message(), None)
        variables = json.loads(req.data or b"{}")["variables"]
        first = variables["first"]
        offset = int(variables["after"]) if variables["after"] else 0
        nodes = self.releases[offset : offset + first]
        end = offset + first
        has_next = end < len(self.releases)
        body = {
            "data": {
                "repository": {
                    "releases": {
                        "pageInfo": {
                            "hasNextPage": has_next,
                            "endCursor": str(end) if has_next else None,
                        },
                        "nodes": nodes,
                    }
                }
            }
        }
        return BytesIO(json.dumps(body).encode())

    def body_json(self, index: int) -> dict[str, object]:
        body = self.requests[index]["body"]
        assert isinstance(body, bytes)
        parsed: dict[str, object] = json.loads(body)
        return parsed

    def graphql_variables(self) -> list[dict[str, object]]:
        variables = []
        for index, request in enumerate(self.requests):
            if str(request["url"]).endswith("/graphql"):
                variables.append(self.body_json(index)["variables"])
        return variables

    def urls(self) -> list[str]:
        return [str(request["url"]) for request in self.requests]

    def header(self, index: int, name: str) -> str | None:
        headers = self.requests[index]["headers"]
        assert isinstance(headers, dict)
        return next(
            (value for key, value in headers.items() if key.lower() == name.lower()),
            None,
        )


def fetch(url: str, server: FakeGitHub, limit: int = 1000) -> list[Version]:
    with unittest.mock.patch("urllib.request.urlopen", server.urlopen):
        return fetch_github_versions_from_releases(
            urlparse(url), "openai", "codex", limit
        )


@pytest.mark.usefixtures("github_token")
def test_graphql_pagination_and_prerelease() -> None:
    server = FakeGitHub(RELEASES)
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == [
        node["tagName"] for node in RELEASES
    ]
    assert [version.prerelease for version in versions] == [
        node["isPrerelease"] for node in RELEASES
    ]
    assert server.urls() == ["https://api.github.com/graphql"] * 3
    assert [request["method"] for request in server.requests] == ["POST"] * 3
    variables = server.graphql_variables()
    assert [variable["first"] for variable in variables] == [100, 100, 100]
    assert [variable["after"] for variable in variables] == [None, "100", "200"]
    assert {variable["owner"] for variable in variables} == {"openai"}
    assert {variable["repo"] for variable in variables} == {"codex"}
    query = server.body_json(0)["query"]
    assert "tagName" in query
    assert "isPrerelease" in query
    assert "CREATED_AT" in query
    assert "DESC" in query
    assert server.header(0, "Authorization") == "Bearer test-token"
    assert server.header(0, "Content-Type") == "application/json"


@pytest.mark.usefixtures("github_token")
@pytest.mark.parametrize(
    ("limit", "expected_firsts"),
    [(150, [100, 50]), (10, [10]), (0, [])],
)
def test_graphql_respects_limit(limit: int, expected_firsts: list[int]) -> None:
    server = FakeGitHub(RELEASES)
    versions = fetch("https://github.com/openai/codex", server, limit)
    assert len(versions) == limit
    assert [
        variable["first"] for variable in server.graphql_variables()
    ] == expected_firsts


@pytest.mark.usefixtures("github_token")
@pytest.mark.parametrize(
    ("url", "expected_endpoint"),
    [
        ("https://github.com/openai/codex", "https://api.github.com/graphql"),
        ("https://api.github.com/openai/codex", "https://api.github.com/graphql"),
        ("https://ghe.example.com/openai/codex", "https://ghe.example.com/api/graphql"),
    ],
)
def test_graphql_endpoint(url: str, expected_endpoint: str) -> None:
    server = FakeGitHub(SMALL_RELEASES)
    versions = fetch(url, server)
    assert len(versions) == len(SMALL_RELEASES)
    assert server.urls() == [expected_endpoint]


@pytest.mark.usefixtures("github_token")
@pytest.mark.parametrize(
    "graphql_mode",
    ["errors", "http403", "http404", "malformed", "incomplete"],
)
def test_graphql_failure_falls_back_to_rest(graphql_mode: str) -> None:
    server = FakeGitHub(SMALL_RELEASES, graphql_mode=graphql_mode)
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == [
        node["tagName"] for node in SMALL_RELEASES
    ]
    assert server.urls()[0] == "https://api.github.com/graphql"
    assert server.urls()[1:] == [
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=1"
    ]
    assert server.header(1, "Authorization") == "Bearer test-token"


@pytest.mark.usefixtures("github_token")
def test_graphql_mid_pagination_failure_recovers_via_rest() -> None:
    server = FakeGitHub(RELEASES, graphql_mode="fail_second")
    versions = fetch("https://github.com/openai/codex", server)
    # Partial GraphQL results are discarded, not mixed with REST pages:
    # every release appears exactly once, served by REST from page 1.
    assert [version.number for version in versions] == [
        node["tagName"] for node in RELEASES
    ]
    assert server.urls() == [
        "https://api.github.com/graphql",
        "https://api.github.com/graphql",
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=1",
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=2",
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=3",
    ]


@pytest.mark.usefixtures("github_token")
def test_ghe_graphql_failure_falls_back_to_ghe_rest_base() -> None:
    server = FakeGitHub(SMALL_RELEASES, graphql_mode="errors")
    versions = fetch("https://ghe.example.com/openai/codex", server)
    assert len(versions) == len(SMALL_RELEASES)
    assert server.urls() == [
        "https://ghe.example.com/api/graphql",
        "https://ghe.example.com/api/v3/repos/openai/codex/releases?per_page=100&page=1",
    ]


@pytest.mark.usefixtures("github_token")
def test_graphql_empty_releases_do_not_fall_back() -> None:
    server = FakeGitHub([])
    versions = fetch("https://github.com/openai/codex", server)
    assert versions == []
    assert server.urls() == ["https://api.github.com/graphql"]


@pytest.mark.usefixtures("no_github_token")
def test_without_token_uses_rest_only() -> None:
    server = FakeGitHub(SMALL_RELEASES)
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == [
        node["tagName"] for node in SMALL_RELEASES
    ]
    assert server.urls() == [
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=1"
    ]
    assert server.requests[0]["method"] == "GET"
    assert server.header(0, "Authorization") is None


@pytest.mark.usefixtures("empty_github_token")
def test_empty_token_uses_rest_only() -> None:
    server = FakeGitHub(SMALL_RELEASES)
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == [
        node["tagName"] for node in SMALL_RELEASES
    ]
    # No wasted GraphQL call that would 401 with an empty token.
    assert server.urls() == [
        "https://api.github.com/repos/openai/codex/releases?per_page=100&page=1"
    ]
    assert server.requests[0]["method"] == "GET"


@pytest.mark.usefixtures("github_token")
def test_graphql_skips_draft_releases() -> None:
    server = FakeGitHub(
        [
            {"tagName": "v2.0.0", "isPrerelease": False, "isDraft": True},
            {"tagName": "v1.2.3", "isPrerelease": False, "isDraft": False},
            {"tagName": "v1.2.4-rc.1", "isPrerelease": True, "isDraft": False},
        ]
    )
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == ["v1.2.3", "v1.2.4-rc.1"]
    assert [version.prerelease for version in versions] == [False, True]
    assert "isDraft" in str(server.body_json(0)["query"])


@pytest.mark.usefixtures("github_token")
def test_graphql_skips_null_nodes_and_tags() -> None:
    server = FakeGitHub(
        [
            None,
            {"tagName": None, "isPrerelease": False, "isDraft": False},
            {"tagName": "v1.2.3", "isPrerelease": False, "isDraft": False},
        ]  # type: ignore[list-item]
    )
    versions = fetch("https://github.com/openai/codex", server)
    assert [version.number for version in versions] == ["v1.2.3"]
    assert server.urls() == ["https://api.github.com/graphql"]
