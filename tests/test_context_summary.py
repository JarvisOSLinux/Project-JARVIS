"""The rolling summary when the provider answers with no text (2026-12-05).

A provider can return a message whose content is null; `.strip()` on it
raised 87 times that day ("'NoneType' object has no attribute 'strip'").
"""

from unittest.mock import Mock

import pytest

from jarvis.llm import context_manager
from jarvis.llm.context_manager import ContextManager

_EVICTED = [
    {"role": "user", "content": "Remove these packages"},
    {"role": "assistant", "content": "pacman is asking to confirm."},
]


@pytest.fixture(autouse=True)
def _one_exchange_a_batch(monkeypatch):
    """These cases are about one summary call's answer, not when it comes."""
    monkeypatch.setattr(context_manager, "SUMMARY_BATCH_MESSAGES", len(_EVICTED))


def _manager(answer):
    provider = Mock()
    provider.chat.return_value = answer
    manager = ContextManager(provider=provider, system_prompt="s")
    manager._rolling_summary = "Earlier: the update failed on lib32-audit."
    return manager


@pytest.mark.unit
@pytest.mark.parametrize("answer", [None, "", "  ", '""'])
def test_no_text_keeps_what_left_the_window(answer):
    manager = _manager(answer)
    manager.compress_evicted(_EVICTED)
    summary = manager._rolling_summary
    assert summary.startswith("Earlier: the update failed on lib32-audit.")
    assert "Remove these packages" in summary and "asking to confirm" in summary


@pytest.mark.unit
def test_a_summary_replaces_the_old_one():
    manager = _manager('"The user removed lib32 packages after a conflict."')
    manager.compress_evicted(_EVICTED)
    assert (
        manager._rolling_summary == "The user removed lib32 packages after a conflict."
    )


@pytest.mark.unit
def test_a_failed_call_keeps_what_left_the_window():
    manager = _manager(None)
    manager._provider.chat.side_effect = RuntimeError("429 Too Many Requests")
    manager.compress_evicted(_EVICTED)
    assert "Remove these packages" in manager._rolling_summary
