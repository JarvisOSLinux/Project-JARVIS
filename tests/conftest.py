"""
Test configuration and fixtures for JARVIS
"""

import os
import tempfile
from unittest.mock import AsyncMock, Mock, patch

import pytest

# The unit suite must never touch the desktop: on a machine with notify-send
# (or another toast backend) installed, confirmation tests would otherwise pop
# real Allow/Deny notifications — the cross-platform face of #174. The
# platform layer honors this ahead of backend detection.
os.environ["JARVIS_DISABLE_NOTIFICATIONS"] = "1"

# Same defect class, filesystem edition (#231): the suite must never write
# into the real ~/.local/share/jarvis. Config reads JARVIS_DATA_DIR at import
# time and conftest imports before any test module, so pointing it at a
# per-run temp dir here keeps GoalManager archives (and anything else
# data-dir-relative) off the user's machine.
os.environ["JARVIS_DATA_DIR"] = tempfile.mkdtemp(prefix="jarvis-test-data-")

# And the config dir. providers.json holds the user's API keys, and since the
# version-2 migration (#291) reading an old one rewrites it: four TUI tests open
# the settings window, which lists providers, and converted a real file that
# way while the daemon in use still expected the old format.
_test_config_dir = tempfile.mkdtemp(prefix="jarvis-test-config-")
os.environ["JARVIS_CONFIG_DIR"] = _test_config_dir
os.environ["PROVIDERS_FILE"] = os.path.join(_test_config_dir, "providers.json")


@pytest.fixture(autouse=True)
def _no_installed_servers(monkeypatch):
    """Keep this machine's installed MCP servers out of every ROOT context.

    The system scope (/usr/share/mcp/installed) is outside any temp HOME, so a
    developer's root shell server would otherwise show up in tests that read
    the context. Tests of the INSTALLED_SERVERS block point it elsewhere.
    """
    monkeypatch.setattr(
        "jarvis.runtime.root_context._installed_dirs", lambda: (), raising=True
    )


@pytest.fixture(autouse=True)
def _summaries_inline(monkeypatch):
    """A rolling summary runs where it is asked for, not on a thread of its own.

    Tests count the model's calls as they happen; the tests of the thread
    (`tests/test_long_steps.py`) put it back.
    """
    from jarvis.llm import context_manager

    monkeypatch.setattr(context_manager, "_in_background", lambda job: job())


@pytest.fixture(autouse=True)
def _no_llama_server(monkeypatch):
    """No test starts llama-server or downloads its model (#352).

    An unpatched embeddings setup pulled nomic-embed-text (~146 MB) into the
    test HOME and left a llama-server running after the run. With no binary
    found, `_spawn` stops before `models.ensure`, as on CI. Tests of the runner
    patch `find_binary` themselves.
    """
    monkeypatch.setattr("jarvis.llm.runner.find_binary", lambda: None)


@pytest.fixture
def temp_env_file():
    """Create a temporary .env file for testing"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
        f.write("""DISPATCH_TIMEOUT=30
OUTPUT_MODE=text
""")
        f.flush()
        yield f.name
    os.unlink(f.name)


@pytest.fixture
def mock_config():
    """Mock configuration for testing"""
    return {
        "DISPATCH_TIMEOUT": 60,
        "OUTPUT_MODE": "text",
        "LOG_LEVEL": "INFO",
    }


@pytest.fixture
def mock_system_info():
    """Mock system information"""
    return {
        "system": "linux",
        "release": "5.4.0",
        "version": "#1 SMP Debian",
        "machine": "x86_64",
        "shell": ["bash", "-lc"],
    }


@pytest.fixture
def mock_llm():
    """Create a mock LLM that returns dispatch-format responses."""
    llm = Mock()
    llm.ask = Mock(
        return_value={"action": "respond", "output": "Hello! How can I help you?"}
    )
    llm.reset_history = Mock()
    llm.provider = Mock()
    llm.provider.model = "test-model"
    return llm


@pytest.fixture
def mock_dispatch_adapter():
    """Create a mock DispatchAdapter."""
    adapter = Mock()
    adapter.is_connected = False
    adapter.connect = AsyncMock()
    adapter.disconnect = AsyncMock()
    adapter.send_tasks = AsyncMock(return_value={"pids": [1, 2]})
    adapter.kill_tasks = AsyncMock(return_value={"killed": [1, 2]})
    adapter.set_timer = AsyncMock(return_value={"pid": 99})
    adapter.get_signal_window = AsyncMock(return_value=[])
    return adapter


@pytest.fixture
def mock_goal_manager():
    """Create a real GoalManager (it has no external dependencies)."""
    from jarvis.dispatch.goal_manager import GoalManager

    return GoalManager()


@pytest.fixture
def mock_event_merger():
    """Create a mock EventMerger."""
    merger = Mock()
    merger.start = Mock()
    merger.stop = AsyncMock()
    return merger


@pytest.fixture
def mock_output_manager():
    """Create a mock OutputManager."""
    om = Mock()
    om.handle_response = Mock()
    om.get_current_mode = Mock(return_value="text")
    om.is_voice_mode = Mock(return_value=False)
    om.has_tts = Mock(return_value=False)
    return om


@pytest.fixture
def mock_task_parser():
    """Create a real TaskParser (it's stateless, no external dependencies)."""
    from jarvis.core.command_parser import TaskParser

    return TaskParser()


@pytest.fixture
def temp_test_directory():
    """Create a temporary directory with test files"""
    from tests.integration_utils import create_temp_directory_with_files

    test_files = {
        "test.txt": "Hello World",
        "subdir/test.py": 'print("test")',
        "data.json": '{"key": "value"}',
    }

    temp_dir = create_temp_directory_with_files(test_files)
    yield temp_dir

    import shutil

    try:
        shutil.rmtree(temp_dir)
    except Exception:
        pass


@pytest.fixture
def jarvis_instance(
    mock_llm,
    mock_dispatch_adapter,
    mock_goal_manager,
    mock_event_merger,
    mock_task_parser,
    mock_output_manager,
):
    """Create a Jarvis instance with mocked dependencies for the dispatch architecture."""
    from jarvis.main import Jarvis

    with patch(
        "jarvis.core.component_factory.ComponentFactory.create_all_components"
    ) as mock_create_all:
        mock_create_all.return_value = {
            "llm": mock_llm,
            "dispatch_adapter": mock_dispatch_adapter,
            "goal_manager": mock_goal_manager,
            "event_merger": mock_event_merger,
            "task_parser": mock_task_parser,
            "output_manager": mock_output_manager,
            "contextor": None,
            "embeddings": None,
            "kernel_client": Mock(available=False),
            "confirmation_manager": Mock(),
            "tts": None,
            "voice_manager": None,
        }

        jarvis = Jarvis(text_mode=True)
        yield jarvis
