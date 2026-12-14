from __future__ import annotations

import unittest.mock
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

from nix_update.version import VersionFetchConfig, fetch_latest_version
from nix_update.version.version import VersionPreference

if TYPE_CHECKING:
    from urllib.request import Request

    from tests import conftest

TEST_ROOT = Path(__file__).parent.resolve()


class FakeResponse(BytesIO):
    headers: ClassVar = {}


def fake_urlopen(req: Request, timeout: float | None = None) -> FakeResponse:
    del timeout  # Unused in test
    url = req.get_full_url()
    if url.endswith("releases.atom"):
        name = "test_branch_releases.atom"
    elif "/releases?per_page=100" in url:
        name = "test_branch_releases.json"
    else:
        name = "test_branch_commits_master.atom"
    return FakeResponse(TEST_ROOT.joinpath(name).read_bytes())


def test_branch(helpers: conftest.Helpers) -> None:
    del helpers
    with unittest.mock.patch("urllib.request.urlopen", fake_urlopen):
        assert (
            fetch_latest_version(
                urlparse("https://github.com/Mic92/nix-update"),
                VersionFetchConfig(
                    preference=VersionPreference.BRANCH,
                    version_regex="(.*)",
                    branch="master",
                ),
            ).number
            == "1.2.0-unstable-2024-02-19"
        )


def test_branch_releases(helpers: conftest.Helpers) -> None:
    del helpers
    with unittest.mock.patch("urllib.request.urlopen", fake_urlopen):
        assert (
            fetch_latest_version(
                urlparse("https://github.com/Mic92/nix-update"),
                VersionFetchConfig(
                    preference=VersionPreference.BRANCH,
                    version_regex="(.*)",
                    branch="master",
                    fetcher_args={"use_github_releases": True},
                ),
            ).number
            == "1.2.0-unstable-2024-02-19"
        )
