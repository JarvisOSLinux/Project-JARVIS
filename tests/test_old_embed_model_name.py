"""EMBED_MODEL still holding Ollama's name stopped memory without a word (#347).

Session 43940ebc (2026-11-20): `EMBED_MODEL=nomic-embed-text`, from a template
older than llama-server, failed before the download, so JARVIS ran ten days
with no embeddings: tool search fell back to keywords and contextor refused
every chat turn, and the template's `LOG_FILE=` had turned the log file off.
"""

from unittest.mock import Mock

import pytest

from jarvis.config import chosen_before_header
from jarvis.contextor.adapter import ContextorAdapter
from jarvis.contextor.embeddings import LlamaEmbeddings

GGUF = "nomic-ai/nomic-embed-text-v1.5-GGUF:Q8_0"


@pytest.mark.unit
class TestTheOldName:
    def test_a_managed_server_gets_the_gguf(self, monkeypatch):
        monkeypatch.setattr("jarvis.config.Config.EMBED_URL", "")
        assert LlamaEmbeddings(model="nomic-embed-text").model == GGUF

    def test_a_server_jarvis_does_not_run_keeps_its_name(self):
        embeddings = LlamaEmbeddings(
            model="nomic-embed-text", base_url="http://localhost:11434"
        )
        assert embeddings.model == "nomic-embed-text"

    def test_any_other_spec_is_unchanged(self, monkeypatch):
        monkeypatch.setattr("jarvis.config.Config.EMBED_URL", "")
        assert LlamaEmbeddings(model="a/b-GGUF:Q4_K_M").model == "a/b-GGUF:Q4_K_M"


@pytest.mark.unit
class TestARefusedStore:
    def _adapter(self, answer):
        adapter = ContextorAdapter()
        adapter._connected = True
        adapter._send = Mock(return_value=answer)
        return adapter

    def test_is_said_once(self, caplog):
        adapter = self._adapter({"ok": False, "error": "empty vector"})
        adapter._auto_store_message("hello", "user_prompt", "s1")
        adapter._auto_store_message("again", "user_prompt", "s1")
        warned = [r for r in caplog.records if "not being saved" in r.getMessage()]
        assert len(warned) == 1
        assert "empty vector" in warned[0].getMessage()

    def test_a_stored_turn_says_nothing(self, caplog):
        adapter = self._adapter({"ok": True})
        adapter._auto_store_message("hello", "user_prompt", "s1")
        assert not [r for r in caplog.records if "not being saved" in r.getMessage()]


@pytest.mark.unit
def test_the_templates_empty_log_file_is_nobodys_choice():
    assert not chosen_before_header("LOG_FILE", "", {})
    assert chosen_before_header("LOG_FILE", "off", {})
