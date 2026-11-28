"""Draw a mermaid fence as Unicode art fitted to the transcript width."""

from __future__ import annotations

from typing import Any

from rich.text import Text
from termaid import render_rich, type_problem
from termaid.utils import fit_to_width


def is_mermaid(language: str | None) -> bool:
    """Whether a fence info string names a mermaid diagram."""
    if not language:
        return False
    words = language.split()
    return bool(words) and words[0].lower() == "mermaid"


def draw(source: str, width: int, *, partial: bool = False) -> Text | None:
    """The diagram as colored text, or None when it cannot be drawn.

    ``partial`` is for a fence that is still arriving. The drawing is fitted
    to ``width`` columns. A type termaid does not draw, or a render that
    fails, returns None so the fence can stay highlighted source.
    """
    if width < 1 or not source.strip():
        return None
    try:
        if type_problem(source):
            return None

        def render(**overrides: Any) -> Text:
            return render_rich(
                source,
                theme="dracula",
                partial=partial,
                **overrides,
            )

        drawn = render()
        if not drawn.plain.strip():
            return None
        fitted = fit_to_width(render, drawn, width, plain=lambda text: text.plain)
    except Exception:
        return None
    if not isinstance(fitted, Text) or not fitted.plain.strip():
        return None
    return fitted
