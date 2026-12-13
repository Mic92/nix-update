from __future__ import annotations

import base64
import json
import netrc
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from http import HTTPStatus
from http.client import IncompleteRead
from typing import Any
from urllib.parse import ParseResult, unquote, urlparse
from xml.etree.ElementTree import Element, ParseError

from nix_update.errors import VersionError
from nix_update.utils import info, remove_control_chars

from .gitea import is_gitea_host
from .http import DEFAULT_TIMEOUT
from .version import Version

# https://github.com/NixOS/nixpkgs/blob/13ae608185b2430ebffc8b181fa9a854cd241007/pkgs/build-support/fetchgithub/default.nix#L133-L143
GITHUB_PUBLIC = re.compile(
    r"^/(?P<owner>[^~]+?)/(?P<repo>.+?)(\.git)?/archive/(?P<revWithTag>.+).tar.gz$",
)
GITHUB_PUBLIC_GENERAL = re.compile(r"^/(?P<owner>[^~]+?)/(?P<repo>.+?)(\.git)?(/|$)")
GITHUB_PRIVATE = re.compile(
    r"^(/api/v3)?/repos/(?P<owner>[^~]+?)/(?P<repo>.+?)/tarball/(?P<revWithTag>.+)$",
)


def match_github_url(url: ParseResult) -> re.Match[str] | None:
    if url.netloc == "github.com":
        return (
            GITHUB_PUBLIC.match(url.path)
            or GITHUB_PRIVATE.match(url.path)
            or GITHUB_PUBLIC_GENERAL.match(url.path)
        )
    # The archive/tarball patterns are host-agnostic to support GitHub
    # Enterprise, but Gitea/Forgejo serve the same paths *and* a releases.atom
    # that only lists releases, not tags. Leave those to the Gitea fetcher.
    m = GITHUB_PUBLIC.match(url.path) or GITHUB_PRIVATE.match(url.path)
    if m and is_gitea_host(url.netloc):
        return None
    return m


def version_from_entry(entry: Element) -> Version:
    if entry is None:
        msg = "No release found"
        raise VersionError(msg)
    link = entry.find("{http://www.w3.org/2005/Atom}link")
    if link is None:
        msg = "Cannot parse ATOM feed: missing link element"
        raise VersionError(msg)
    href = link.attrib["href"]
    url = urlparse(href)
    # TODO: set pre-release flag
    return Version(unquote(url.path.split("/")[-1]))


def _dorequest(
    url: ParseResult,
    feed_url: str,
    extra_headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> bytes | None:
    # A body makes this a POST (GitHub's GraphQL API); without one it is
    # the plain GET every existing caller expects.
    request = urllib.request.Request(feed_url, headers=extra_headers or {}, data=data)

    try:
        netrccreds = netrc.netrc().authenticators(url.netloc)
        if netrccreds is not None:
            info("using netrc file")
            encoded = f"{netrccreds[0]}:{netrccreds[2]}".encode()
            encodedcreds = base64.b64encode(encoded).decode()
            request.add_header("Authorization", f"Basic {encodedcreds}")
    except FileNotFoundError:
        pass
    except netrc.NetrcParseError:
        info(
            "unable to parse netrc file, please verify content / owner-only permissions (chmod 600)",
        )

    try:
        with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        if e.code == HTTPStatus.NOT_FOUND:
            info(f"HTTP 404: {feed_url} not found")
            return None
        raise


def fetch_github_versions(
    url: ParseResult,
    extra_args: dict[str, Any] | None = None,
) -> list[Version]:
    urlmatch = match_github_url(url)
    if not urlmatch:
        return []
    owner, repo = urlmatch.group("owner"), urlmatch.group("repo")
    if extra_args is not None and extra_args.get("use_github_releases"):
        limit = extra_args.get("github_releases_limit", DEFAULT_RELEASES_LIMIT)
        return fetch_github_versions_from_releases(url, owner, repo, limit)
    return fetch_github_versions_from_feed(url, owner, repo)


# Bounds API usage on repos with thousands of releases.
DEFAULT_RELEASES_LIMIT = 1000
RELEASES_PER_PAGE = 100


def _fetch_releases_rest(
    url: ParseResult,
    api_base: str,
    extra_headers: dict[str, str],
    limit: int,
) -> list[Version]:
    # Releases are ordered by creation date, not version, so the wanted
    # release can sit on any page.
    versions: list[Version] = []
    page = 1
    while len(versions) < limit:
        github_url = f"{api_base}/releases?per_page={RELEASES_PER_PAGE}&page={page}"
        info(f"fetch {github_url}")
        resp = _dorequest(url, github_url, extra_headers)
        if resp is None:
            break
        try:
            releases = json.loads(resp)
        except json.JSONDecodeError:
            info("unable to parse github response, ignoring")
            break
        versions.extend(Version(r["tag_name"], r["prerelease"]) for r in releases)
        if len(releases) < RELEASES_PER_PAGE:
            break
        page += 1
    return versions


# Only the two fields nix-update reads. The REST API instead embeds
# every release asset, so one page for a repo like openai/codex is
# 33 MB where this query needs a few kilobytes -- and cannot time out
# server-side for size reasons.
_GRAPHQL_RELEASES_QUERY = """
query($owner: String!, $repo: String!, $first: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    releases(
      first: $first
      after: $after
      orderBy: {field: CREATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes { tagName isPrerelease isDraft }
    }
  }
}
"""


def _graphql_endpoint(url: ParseResult) -> str:
    if url.netloc in {"github.com", "api.github.com"}:
        return "https://api.github.com/graphql"
    # GitHub Enterprise serves GraphQL next to (not under) /api/v3.
    return f"https://{url.netloc}/api/graphql"


def _fetch_releases_graphql(
    url: ParseResult,
    owner: str,
    repo: str,
    token: str,
    limit: int,
) -> list[Version] | None:
    """Fetch releases via GraphQL, or ``None`` to fall back to REST."""
    endpoint = _graphql_endpoint(url)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    versions: list[Version] = []
    after: str | None = None
    try:
        while len(versions) < limit:
            payload = json.dumps(
                {
                    "query": _GRAPHQL_RELEASES_QUERY,
                    "variables": {
                        "owner": owner,
                        "repo": repo,
                        "first": min(RELEASES_PER_PAGE, limit - len(versions)),
                        "after": after,
                    },
                }
            ).encode()
            info(f"fetch {endpoint}")
            resp = _dorequest(url, endpoint, headers, data=payload)
            if resp is None:
                return None
            decoded = json.loads(resp)
            if not isinstance(decoded, dict) or "errors" in decoded:
                info("graphql releases request returned errors, falling back to REST")
                return None
            releases = decoded["data"]["repository"]["releases"]
            nodes = releases["nodes"]
            for node in nodes:
                if node is None or node.get("isDraft") or not node.get("tagName"):
                    continue
                versions.append(Version(node["tagName"], node["isPrerelease"]))
            page_info = releases["pageInfo"]
            if not page_info["hasNextPage"] or not nodes:
                break
            after = page_info["endCursor"]
            if after is None:
                break
    except (
        OSError,
        IncompleteRead,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as e:
        info(f"graphql releases request failed ({e}), falling back to REST")
        return None
    else:
        return versions


def fetch_github_versions_from_releases(
    url: ParseResult,
    owner: str,
    repo: str,
    limit: int = DEFAULT_RELEASES_LIMIT,
) -> list[Version]:
    api_base = f"https://api.github.com/repos/{owner}/{repo}"
    if url.netloc not in {"github.com", "api.github.com"}:
        api_base = f"https://{url.netloc}/api/v3/repos/{owner}/{repo}"

    token = os.environ.get("GITHUB_TOKEN")
    extra_headers = {} if token is None else {"Authorization": f"Bearer {token}"}

    if token:
        # GraphQL needs authentication, without a token REST is the
        # only option. REST also remains the fallback whenever GraphQL
        # is unavailable (old GHE, errors, unexpected shapes), so this
        # is strictly an optimisation where a token is already present.
        versions = _fetch_releases_graphql(url, owner, repo, token, limit)
        if versions is not None:
            return versions
    return _fetch_releases_rest(url, api_base, extra_headers, limit)


def fetch_github_versions_from_feed(
    url: ParseResult,
    owner: str,
    repo: str,
) -> list[Version]:
    server = url.netloc
    # unfortunately github requires this if condition
    if url.netloc == "api.github.com":
        server = "github.com"
    # TODO fallback to tags?
    feed_url = f"https://{server}/{owner}/{repo}/releases.atom"
    info(f"fetch {feed_url}")
    resp = _dorequest(url, feed_url)
    if resp is None:
        return []
    text = remove_control_chars(resp.decode())
    try:
        tree = ET.fromstring(text)
    except ParseError:
        info("unable to parse github response, ignoring")
        return []
    releases = tree.findall(".//{http://www.w3.org/2005/Atom}entry")
    return [version_from_entry(x) for x in releases]


def fetch_github_snapshots(
    url: ParseResult,
    branch: str,
    extra_args: dict[str, Any] | None = None,
) -> list[Version]:
    urlmatch = match_github_url(url)
    if not urlmatch:
        return []
    server = url.netloc
    # unfortunately github requires this if condition
    if url.netloc == "api.github.com":
        server = "github.com"
    owner, repo = urlmatch.group("owner"), urlmatch.group("repo")
    feed_url = f"https://{server}/{owner}/{repo}/commits/{branch}.atom"
    info(f"fetch {feed_url}")
    resp = _dorequest(url, feed_url)
    if resp is None:
        return []
    text = remove_control_chars(resp.decode())
    try:
        tree = ET.fromstring(text)
    except ParseError:
        info("unable to parse github response, ignoring")
        return []
    commits = tree.findall(".//{http://www.w3.org/2005/Atom}entry")

    version_fetcher = (
        fetch_github_versions_from_releases
        if extra_args is not None and extra_args.get("use_github_releases")
        else fetch_github_versions_from_feed
    )
    versions = version_fetcher(url, owner, repo)
    version_numbers = [version.number for version in versions] + ["0"]

    for entry in commits:
        link = entry.find("{http://www.w3.org/2005/Atom}link")
        if link is None:
            msg = "Cannot parse ATOM feed: missing link"
            raise VersionError(msg)

        updated = entry.find("{http://www.w3.org/2005/Atom}updated")
        if updated is None:
            msg = "Cannot parse ATOM feed: missing updated element"
            raise VersionError(msg)
        if updated.text is None:
            msg = "Cannot parse ATOM feed: updated element has no text"
            raise VersionError(msg)

        url = urlparse(link.attrib["href"])
        commit = url.path.rsplit("/", maxsplit=1)[-1]
        date = updated.text.split("T", maxsplit=1)[0]
        return [
            Version(f"{version}-unstable-{date}", rev=commit)
            for version in version_numbers
        ]

    return []
