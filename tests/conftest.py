"""Shared test safety (I9): no test may ask the real npm registry."""

import pytest

import agents.h2b_ui_stack as h2b_ui_stack


@pytest.fixture(autouse=True)
def no_real_npm_view(monkeypatch):
    def refuse(names, *args, **kwargs):
        raise AssertionError(f"a test tried to run the real 'npm view' for {names}; pass lookup_versions")

    monkeypatch.setattr(h2b_ui_stack, "npm_current_versions", refuse)
