from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_headless_reader_by_default(request, monkeypatch):
    """Keep the full suite offline and browser-free unless a test opts in explicitly."""
    node_path = Path(str(request.node.path))
    if node_path.name == "test_headless_reader.py":
        return
    if "headless_reader" in request.fixturenames:
        return

    from find_problem.headless_reader import HeadlessHTMLReader

    monkeypatch.setattr(
        HeadlessHTMLReader,
        "read_article",
        lambda self, *args, **kwargs: (None, None),
    )
