"""Syntax-aware edits of Nix files."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ast_grep_py import SgRoot

if TYPE_CHECKING:
    from ast_grep_py import SgNode


Edit = tuple[int, int, str]


def parse(text: str) -> SgNode | None:
    """Parse Nix code; None for anything else, such as JSON given via --override-filename."""
    root = SgRoot(text, "nix").root()
    return None if root.find(kind="ERROR") else root


def bindings(root: SgNode, name: str, *, nested: bool = False) -> list[SgNode]:
    """All ``name = ...;`` bindings, with ``nested`` also ``name.<...> = ...;``."""
    return [
        binding
        for binding in root.find_all(kind="binding")
        if (attrpath := binding.field("attrpath"))
        and (
            attrpath.text() == name
            or (nested and attrpath.text().startswith(f"{name}."))
        )
    ]


def whole_lines(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen the span to full lines if nothing else is on them."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0 or text[line_start:start].strip() or text[end:line_end].strip():
        return start, end
    return line_start, line_end + 1


def apply_edits(text: str, edits: list[Edit]) -> str:
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def replace_in_strings(
    text: str, old: str, new: str, *, whole: bool = False, line: int | None = None
) -> str:
    """Replace ``old`` inside string literals and comments, leaving code alone.

    With ``whole`` only strings that are exactly ``old`` are replaced, and
    ``line`` limits the replacement to that 1-based line.
    """
    if not old:
        return text
    root = parse(text)
    if root is None:
        if whole:
            old, new = f'"{old}"', f'"{new}"'
        lines = text.splitlines(keepends=True)
        return "".join(
            item.replace(old, new) if line in (None, number) else item
            for number, item in enumerate(lines, 1)
        )

    edits: list[Edit] = []
    # Comments often link to the pinned rev, so partial matches follow there too
    kinds = ["string_fragment", "uri_expression"] + ([] if whole else ["comment"])
    for kind in kinds:
        for node in root.find_all(kind=kind):
            rng = node.range()
            if line is not None and rng.start.line != line - 1:
                continue
            content = node.text()
            if whole:
                parent = node.parent()
                if parent is None or parent.text() != f'"{old}"':
                    continue
            if old in content:
                edits.append(
                    (rng.start.index, rng.end.index, content.replace(old, new))
                )
    return apply_edits(text, edits)
