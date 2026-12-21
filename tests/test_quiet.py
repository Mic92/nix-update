from __future__ import annotations

import io
from typing import TYPE_CHECKING

from nix_update import utils

if TYPE_CHECKING:
    import pytest


def test_info_is_shown_by_default() -> None:
    out = io.StringIO()
    utils.color_text(32, file=out)("hello")
    assert "hello" in out.getvalue()


def test_info_is_hidden_when_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(utils, "LOG_LEVEL", utils.LogLevel.WARNING)
    out = io.StringIO()
    utils.color_text(32, file=out)("hello")
    assert out.getvalue() == ""
