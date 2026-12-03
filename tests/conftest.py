"""Shared test safety: no test may ask the real npm registry (I9) or wait for a Gemini retry (I16)."""

import pytest

import agents.gemini_call as gemini_call
import agents.h2b_ui_stack as h2b_ui_stack


@pytest.fixture(autouse=True)
def no_real_npm_view(monkeypatch):
    def refuse(names, *args, **kwargs):
        raise AssertionError(f"a test tried to run the real 'npm view' for {names}; pass lookup_versions")

    monkeypatch.setattr(h2b_ui_stack, "npm_current_versions", refuse)


@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch):
    """The 30 s wait before a Gemini retry is recorded, never slept."""
    waits = []
    monkeypatch.setattr(gemini_call, "wait", waits.append)
    return waits
