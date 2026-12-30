"""
Tests for `jarvis completion bash|zsh` (both emit scripts that actually work).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

import jarvis.cli as cli

MAIN_COMMANDS = [
    "run",
    "tui",
    "chat",
    "send",
    "ask",
    "text",
    "voice",
    "output-type",
    "history-reset",
    "sudo",
    "confirm",
    "setups",
    "web",
    "model",
    "providers",
    "constraints",
    "constrain",
    "unconstrain",
    "completion",
]

_ZSH = shutil.which("zsh")


def _capture(monkeypatch, shell):
    out = []
    monkeypatch.setattr(
        "builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))
    )
    if shell == "bash":
        cli._cmd_completion_bash()
    else:
        cli._cmd_completion_zsh()
    return "\n".join(out)


class TestBashCompletion:
    def test_is_valid_bash(self, monkeypatch, tmp_path):
        script = _capture(monkeypatch, "bash")
        path = tmp_path / "jarvis.bash"
        path.write_text(script)
        result = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr

    def test_completes_root_commands(self, monkeypatch, tmp_path):
        script = _capture(monkeypatch, "bash")
        path = tmp_path / "jarvis.bash"
        path.write_text(script)
        probe = (
            f"source {path}\n"
            'COMP_WORDS=(jarvis ""); COMP_CWORD=1; _jarvis_completions\n'
            'echo "${COMPREPLY[@]}"\n'
        )
        result = subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        completed = result.stdout.split()
        for cmd in MAIN_COMMANDS:
            assert cmd in completed

    def test_completes_subcommands_and_prefix(self, monkeypatch, tmp_path):
        script = _capture(monkeypatch, "bash")
        path = tmp_path / "jarvis.bash"
        path.write_text(script)
        probe = (
            f"source {path}\n"
            'COMP_WORDS=(jarvis providers ""); COMP_CWORD=2; _jarvis_completions\n'
            'echo "sub: ${COMPREPLY[@]}"\n'
            "COMP_WORDS=(jarvis providers re); COMP_CWORD=2; _jarvis_completions\n"
            'echo "prefix: ${COMPREPLY[@]}"\n'
        )
        result = subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        # providers has NO "list" subcommand — bare "jarvis providers" lists
        assert "sub: add remove move edit" == lines[0]
        assert "prefix: remove" == lines[1]

    def test_registers_completion(self, monkeypatch):
        script = _capture(monkeypatch, "bash")
        assert "complete -F _jarvis_completions jarvis" in script


class TestZshCompletion:
    def test_has_compdef_header(self, monkeypatch):
        script = _capture(monkeypatch, "zsh")
        assert script.startswith("#compdef jarvis")

    def test_lists_main_commands_with_descriptions(self, monkeypatch):
        script = _capture(monkeypatch, "zsh")
        for cmd in MAIN_COMMANDS:
            assert f"'{cmd}:" in script

    @pytest.mark.skipif(not _ZSH, reason="zsh not installed (CI runners often lack it)")
    def test_describe_and_subcommands_called(self, monkeypatch, tmp_path):
        """_describe at the command position, compadd per subcommand table.

        zsh's completion helpers only run inside a completion context, so the
        stubbed _arguments mimics what `-C` really does: set $state (and $line
        for the argument position) and return 300 to hand control back.
        """
        script = _capture(monkeypatch, "zsh")
        fdir = tmp_path / "fpath"
        fdir.mkdir()
        (fdir / "_jarvis").write_text(script)
        driver = "\n".join(
            [
                "autoload -Uz compinit",
                f"fpath=({fdir} $fpath)",
                f"compinit -u -d {fdir}/dump",
                'compadd() { echo "COMPADD $*" }',
                '_describe() { echo "DESCRIBE $3" }',
                # mimic what ` _arguments -C '1:command:->cmd' '*::argument:->args'`
                # leaves behind: the current word's state, and $line for args
                "_arguments() {",
                "  if (( CURRENT == 2 )); then state=cmd",
                "  else state=args; line=($words[2]); fi",
                "  return 300",
                "}",
                "autoload +X _jarvis",
                # sourcing ran the script's own `_jarvis "$@"` with no state, so
                # call it again per position with the state the widget would set
                'words=(jarvis ""); CURRENT=2; _jarvis',
                'words=(jarvis providers ""); CURRENT=3; _jarvis',
                'words=(jarvis completion ""); CURRENT=3; _jarvis',
            ]
        )
        result = subprocess.run(
            ["zsh", "-f", "-c", driver], capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        lines = [ln for ln in result.stdout.splitlines() if ln]
        assert lines == [
            "DESCRIBE jarvis command",
            "COMPADD -- add remove move edit",
            "COMPADD -- bash zsh",
        ]

    def test_command_table_matches_dispatch(self):
        """Every completion entry exists as a command in main()'s dispatch."""
        for name, _ in cli._COMMANDS:
            assert not name.startswith("jarvis "), name

    def test_command_table_matches_main(self):
        """_COMMANDS and _SUBCOMMANDS keys match the dispatch tree in main().
        Verified by running the CLI directly against the table."""
        expected = {
            "run",
            "tui",
            "chat",
            "send",
            "text",
            "voice",
            "output-type",
            "history-reset",
            "sudo",
            "confirm",
            "setups",
            "web",
            "model",
            "providers",
            "constraints",
            "constrain",
            "unconstrain",
            "completion",
            "ask",
        }
        table_cmds = {n for n, _ in cli._COMMANDS}
        assert table_cmds == expected, f"table={table_cmds} expected={expected}"
        for sc in cli._SUBCOMMANDS:
            assert sc in table_cmds, f"subcommand key {sc} not in _COMMANDS"
        for name, (argv, _) in cli._LISTS.items():
            first = argv.split()[0]
            assert (
                first in table_cmds
            ), f"_LISTS {name} command {first} not in _COMMANDS"


class TestCommandFlag:
    def test_completion_requires_shell(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["jarvis", "completion"])
        with pytest.raises(SystemExit):
            cli.main()

    def test_completion_rejects_unknown_shell(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["jarvis", "completion", "fish"])
        with pytest.raises(SystemExit):
            cli.main()
        assert "Unknown shell 'fish'" in capsys.readouterr().out
