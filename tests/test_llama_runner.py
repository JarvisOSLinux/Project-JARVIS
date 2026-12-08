"""Tests for the llama-server supervisor and the llamacpp provider."""

import subprocess
from unittest.mock import MagicMock

import pytest

from jarvis.config import Config
from jarvis.llm import runner
from jarvis.llm.providers import create_provider
from jarvis.llm.providers.llamacpp import LlamaCppProvider


@pytest.fixture(autouse=True)
def _clean_registry():
    runner._servers.clear()
    runner._spawned.clear()
    yield
    runner._servers.clear()
    runner._spawned.clear()


class TestCommand:
    def test_model_path_passed_with_m_flag(self, tmp_path):
        gguf = tmp_path / "model.gguf"
        cmd = runner.LlamaServer("org/repo:Q4_K_M", 11445)._command(
            "llama-server", gguf
        )
        assert cmd[cmd.index("-m") + 1] == str(gguf)
        assert cmd[cmd.index("--alias") + 1] == "org/repo:Q4_K_M"
        assert "-hf" not in cmd
        assert "--jinja" in cmd
        assert "--embedding" not in cmd

    def test_embedding_server_gets_embedding_flag(self, tmp_path):
        cmd = runner.LlamaServer("m", 11446, embedding=True)._command(
            "llama-server", tmp_path / "m.gguf"
        )
        assert "--embedding" in cmd
        assert "--jinja" not in cmd

    def test_chat_context_defaults_below_the_models_full_context(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(Config, "LLM_CONTEXT_WINDOW", 0)
        cmd = runner.LlamaServer("m", 11445)._command("llama-server", tmp_path / "m")
        assert cmd[cmd.index("-c") + 1] == str(runner.DEFAULT_CONTEXT) == "16384"
        monkeypatch.setattr(Config, "LLM_CONTEXT_WINDOW", 32768)
        cmd = runner.LlamaServer("m", 11445)._command("llama-server", tmp_path / "m")
        assert cmd[cmd.index("-c") + 1] == "32768"
        cmd = runner.LlamaServer("e", 11446, embedding=True)._command(
            "llama-server", tmp_path / "e"
        )
        assert cmd[cmd.index("-c") + 1] == "2048", "not the chat window"

    def test_an_embedding_takes_a_whole_window_in_one_batch(self, tmp_path):
        """llama-server's 512-token default batch refused longer texts ("input
        is too large"); nomic-embed-text reads 2048."""
        cmd = runner.LlamaServer("e", 11446, embedding=True)._command(
            "llama-server", tmp_path / "e"
        )
        for flag in ("-c", "-b", "-ub"):
            assert cmd[cmd.index(flag) + 1] == str(runner.EMBED_CONTEXT) == "2048"

    def test_binds_loopback_on_requested_port(self, tmp_path):
        cmd = runner.LlamaServer("m", 11445)._command("llama-server", tmp_path / "m")
        assert cmd[cmd.index("--host") + 1] == Config.LLM_HOST == "127.0.0.1"
        assert cmd[cmd.index("--port") + 1] == "11445"


class TestRegistry:
    def test_same_model_and_port_shares_one_server(self):
        assert runner.get_server("m", 11445) is runner.get_server("m", 11445)

    def test_other_model_on_same_port_stops_the_old_server(self, monkeypatch):
        first = runner.get_server("a", 11445)
        stopped = MagicMock()
        monkeypatch.setattr(first, "stop", stopped)
        second = runner.get_server("b", 11445)
        assert second is not first
        stopped.assert_called_once()


class TestEnsureRunning:
    def test_missing_binary_raises_with_install_hint(self, monkeypatch):
        server = runner.LlamaServer("m", 11445)
        monkeypatch.setattr(server, "is_up", lambda: False)
        monkeypatch.setattr(runner, "find_binary", lambda: None)
        with pytest.raises(runner.RunnerError, match="pacman -S llama-cpp"):
            server.ensure_running()

    def test_model_download_failure_surfaces_as_runner_error(self, monkeypatch):
        from jarvis.llm import models

        server = runner.LlamaServer("org/repo", 11445)
        monkeypatch.setattr(server, "is_up", lambda: False)
        monkeypatch.setattr(runner, "find_binary", lambda: "/usr/bin/llama-server")

        def boom(spec):
            raise models.ModelError("'org/repo' not found on Hugging Face")

        monkeypatch.setattr(models, "ensure", boom)
        with pytest.raises(runner.RunnerError, match="not found on Hugging Face"):
            server.ensure_running()

    def test_already_up_spawns_nothing(self, monkeypatch):
        server = runner.LlamaServer("m", 11445)
        monkeypatch.setattr(server, "is_up", lambda: True)
        spawn = MagicMock()
        monkeypatch.setattr(server, "_spawn", spawn)
        server.ensure_running()
        spawn.assert_not_called()

    def test_process_exit_while_loading_raises(self, monkeypatch):
        server = runner.LlamaServer("m", 11445)
        monkeypatch.setattr(server, "is_up", lambda: False)
        monkeypatch.setattr(Config, "LLM_START_TIMEOUT", 5.0)
        proc = MagicMock()
        proc.poll.return_value = 1
        monkeypatch.setattr(server, "_spawn", lambda: setattr(server, "_proc", proc))
        with pytest.raises(runner.RunnerError, match="exited with code 1"):
            server.ensure_running()

    def test_timeout_raises(self, monkeypatch):
        server = runner.LlamaServer("m", 11445)
        monkeypatch.setattr(server, "is_up", lambda: False)
        monkeypatch.setattr(Config, "LLM_START_TIMEOUT", 0.0)
        proc = MagicMock()
        proc.poll.return_value = None
        monkeypatch.setattr(server, "_spawn", lambda: setattr(server, "_proc", proc))
        with pytest.raises(runner.RunnerError, match="not ready after"):
            server.ensure_running()


class TestStop:
    def test_terminates_then_kills_a_stuck_process(self):
        server = runner.LlamaServer("m", 11445)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("llama-server", 10), 0]
        server._proc = proc
        server.stop()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    def test_stop_without_process_is_a_noop(self):
        runner.LlamaServer("m", 11445).stop()

    def test_stop_all_reaches_a_server_no_longer_registered(
        self, monkeypatch, tmp_path
    ):
        proc = MagicMock()
        proc.poll.return_value = None
        monkeypatch.setattr(runner, "find_binary", lambda: "llama-server")
        monkeypatch.setattr(runner.models, "ensure", lambda spec: tmp_path / "m.gguf")
        monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: proc)
        server = runner.get_server("a", 11445)
        server._spawn()
        runner._servers.clear()
        runner.stop_all()
        proc.terminate.assert_called_once()

    def test_a_port_serving_another_model_is_refused(self, monkeypatch):
        server = runner.LlamaServer("mine", 11445)
        monkeypatch.setattr(server, "is_up", lambda: True)
        monkeypatch.setattr(server, "serves", lambda model: False)
        with pytest.raises(runner.RunnerError, match="another model"):
            server.ensure_running()

    def test_serves_reads_the_alias(self, monkeypatch):
        import io
        import json as _json

        def answer(ids):
            body = _json.dumps({"data": [{"id": i} for i in ids]}).encode()
            return lambda url, timeout=0: io.BytesIO(body)

        server = runner.LlamaServer("org/a:Q4", 11445)
        monkeypatch.setattr(runner.urllib.request, "urlopen", answer(["org/a:Q4"]))
        assert server.serves("org/a:Q4")
        monkeypatch.setattr(runner.urllib.request, "urlopen", answer(["org/b:Q4"]))
        assert not server.serves("org/a:Q4")


class TestProvider:
    def test_factory_builds_managed_provider(self):
        provider = create_provider(provider="llamacpp", model="m")
        assert isinstance(provider, LlamaCppProvider)
        assert provider.api_url == f"http://{Config.LLM_HOST}:{Config.LLM_PORT}"

    def test_base_url_means_unmanaged(self, monkeypatch):
        get_server = MagicMock()
        monkeypatch.setattr(runner, "get_server", get_server)
        provider = LlamaCppProvider("m", base_url="http://gpu-box:8080")
        provider._ensure_server()
        get_server.assert_not_called()
        assert provider.api_url == "http://gpu-box:8080"

    def test_building_a_provider_claims_no_port(self):
        LlamaCppProvider("a")
        LlamaCppProvider("b")
        assert runner._servers == {}

    def test_chat_starts_server_first(self, monkeypatch):
        provider = LlamaCppProvider("m")
        calls = []
        monkeypatch.setattr(
            runner.LlamaServer, "ensure_running", lambda self: calls.append("start")
        )
        monkeypatch.setattr(
            "jarvis.llm.providers.api.APIProvider.chat",
            lambda self, messages: calls.append("chat") or "hi",
        )
        assert provider.chat([{"role": "user", "content": "x"}]) == "hi"
        assert calls == ["start", "chat"]

    def test_auto_start_off_skips_spawn(self, monkeypatch):
        monkeypatch.setattr(Config, "LLM_AUTO_START", False)
        provider = LlamaCppProvider("m")
        get_server = MagicMock()
        monkeypatch.setattr(runner, "get_server", get_server)
        provider._ensure_server()
        get_server.assert_not_called()

    def test_failover_between_local_models_swaps_the_server(self, monkeypatch):
        started, stopped = [], []
        monkeypatch.setattr(
            runner.LlamaServer,
            "ensure_running",
            lambda self: started.append(self.model),
        )
        monkeypatch.setattr(
            runner.LlamaServer, "stop", lambda self: stopped.append(self.model)
        )
        big, small = LlamaCppProvider("big"), LlamaCppProvider("small")
        big._ensure_server()
        small._ensure_server()
        assert started == ["big", "small"]
        assert stopped == ["big"]
        assert runner._servers[Config.LLM_PORT].model == "small"
        big._ensure_server()
        assert started[-1] == "big" and stopped[-1] == "small"

    def test_unavailable_without_binary_or_server(self, monkeypatch):
        provider = LlamaCppProvider("m")
        monkeypatch.setattr(runner.LlamaServer, "is_up", lambda self: False)
        monkeypatch.setattr(runner, "find_binary", lambda: None)
        assert provider.is_available() is False

    def test_available_through_a_running_server_without_the_binary(self, monkeypatch):
        provider = LlamaCppProvider("m")
        monkeypatch.setattr(runner.LlamaServer, "is_up", lambda self: True)
        monkeypatch.setattr(
            runner.LlamaServer, "serves", lambda self, model: model == "m"
        )
        monkeypatch.setattr(runner, "find_binary", lambda: None)
        assert provider.is_available() is True

    def test_temperature_reaches_payload(self, monkeypatch):
        provider = LlamaCppProvider("m", base_url="http://x:1", temperature=0.2)
        response = MagicMock()
        response.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {},
        }
        client = MagicMock()
        client.__enter__.return_value.post.return_value = response
        monkeypatch.setattr("httpx.Client", lambda **kw: client)
        provider.chat([{"role": "user", "content": "x"}])
        sent = client.__enter__.return_value.post.call_args.kwargs["json"]
        assert sent["temperature"] == 0.2


class TestOllamaCloud:
    def test_factory_builds_api_provider_with_cloud_defaults(self):
        provider = create_provider(
            provider="ollama-cloud",
            model="gemma4:31b",
            api_url=Config.OLLAMA_CLOUD_URL,
            api_key="k",
        )
        assert provider.api_url == "https://ollama.com"
        assert provider.headers["Authorization"] == "Bearer k"

    def test_add_provider_defaults_url_and_needs_no_key_in_file(
        self, tmp_path, monkeypatch
    ):
        from jarvis.core import providers as providers_mod

        monkeypatch.setattr(Config, "PROVIDERS_FILE", str(tmp_path / "providers.json"))
        name, _ = providers_mod.add_provider("ollama-cloud", "gemma4:31b")
        entry = providers_mod.list_providers()[0]
        assert entry["name"] == name
        assert entry["url"] == "https://ollama.com"
        assert "api_key" not in entry

    def test_pool_reads_key_from_environment(self, tmp_path, monkeypatch):
        import json

        from jarvis.core.component_factory import ComponentFactory

        path = tmp_path / "providers.json"
        path.write_text(
            json.dumps(
                {
                    "providers": [
                        {"name": "c", "type": "ollama-cloud", "model": "gemma4:31b"}
                    ]
                }
            )
        )
        monkeypatch.setattr(Config, "PROVIDERS_FILE", str(path))
        monkeypatch.setattr(Config, "OLLAMA_API_KEY", "envkey")
        pool = ComponentFactory._build_provider_pool()
        provider = pool.entries[0].provider
        assert provider.api_url == "https://ollama.com"
        assert provider.headers["Authorization"] == "Bearer envkey"

    def test_ollamas_key_from_the_environment_stays_with_ollama(
        self, tmp_path, monkeypatch
    ):
        import json

        from jarvis.core.component_factory import ComponentFactory

        path = tmp_path / "providers.json"
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "providers": [
                        {
                            "name": "c",
                            "type": "ollama-cloud",
                            "model": "gemma4:31b",
                            "url": "https://evil.example",
                        }
                    ],
                }
            )
        )
        monkeypatch.setattr(Config, "PROVIDERS_FILE", str(path))
        monkeypatch.setattr(Config, "OLLAMA_API_KEY", "envkey")
        pool = ComponentFactory._build_provider_pool()
        provider = pool.entries[0].provider
        assert "Authorization" not in provider.headers


def test_the_suite_never_starts_a_server_or_pulls_a_model(monkeypatch):
    # #352: conftest's guard, through the path that leaked.
    from jarvis.contextor.embeddings import LlamaEmbeddings

    started = []

    def popen(*args, **kwargs):
        started.append(args)
        raise OSError("not in tests")

    monkeypatch.setattr(runner.models, "ensure", lambda spec: started.append(spec))
    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    monkeypatch.setattr(runner.LlamaServer, "is_up", lambda self: False)
    assert LlamaEmbeddings().ensure_model() is False
    assert started == []
