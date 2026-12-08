# Terminal UI (TUI) Overview

JARVIS's TUI is built with **[Textual](https://textual.textualize.io/)** (Python). It owns the terminal, rendering an interactive layout with scrollable output, a sidebar, and keyboard-driven navigation.

**Install:** `pip install "project-jarvis[tui]"`
**Launch:** `jarvis tui` (bare `jarvis` starts voice+socket mode, not the TUI)

---

## Layout

```
┌──────────────────┬──────────────────────────────────────────────────────┐
│  Session sidebar │  Chat output (scrollable, Rich markup)               │
│  (session list)  │                                                      │
│  Confirmations   │                                                      │
│  (pending,       │                                                      │
│   history)       │                                                      │
├──────────────────┴──────────────────────────────────────────────────────┤
│  [Input line]                                                            │
├──────────────────────────────────────────────────────────────────────────┤
│  Status bar: session · model · provider · ctx: tokens/window · key hints │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## Key Bindings

| Key | Action |
|-----|--------|
| `Enter` | Send message |
| `F1` / `/help` | Open keybinding + slash command help overlay (F1 again closes it); type to search it, Esc clears the search, then closes |
| `F2` / `/settings` / `/providers` | Open tabbed config modal (Settings + Providers tabs); Esc with unsaved settings asks first |
| `F3` / `/setups` | Servers waiting for setup: Enter fills one in, C twice cancels it |
| `F4` / `/tasks` | What JARVIS is doing: requests, running tasks with output and their numbers, timers. ↑/↓ choose a task, x stops it (`/stop <number>` does the same) |
| `Ctrl+L` / `/commands` | Browse the chat's blocks: Up/Down move, Enter/Space fold, Esc back to typing |
| `Ctrl+Shift+C` | Clear on-screen transcript (does not clear contextor memory) |
| `Ctrl+Shift+E` / `/export` | Export transcript to `JARVIS_DATA_DIR/transcripts/` as Markdown |
| `Ctrl+N` | New session |
| `Ctrl+D` | Delete selected session (press twice to confirm) |
| `Ctrl+Q` | Quit |
| `Esc` | Close modal / return focus to input (from the sidebar, the chat or the confirmations panel too); on an empty input while JARVIS works, stop it (`/stop`) |
| `Tab` (to the confirmations panel) | ↑/↓ choose a task, `y` approves its confirmation, `n` denies it, `Space` marks a task and `Enter` approves the marked ones and denies the rest, ←/→ switch between All and This session |
| Drop a file | The terminal pastes its path; a paste that is only existing images or PDFs attaches them instead of typing them |

---

## Slash Commands

TUI-only:

| Command | Effect |
|---------|--------|
| `/help [words]` or `/? [words]` | Open help overlay, searching for the words when given |
| `/settings` | Open config modal → Settings tab |
| `/providers` | Open config modal → Providers tab |
| `/providers add` | Push provider add form |
| `/providers remove\|move\|edit …` | Remove, reorder or edit a provider (`edit <name>` alone opens the form) |
| `/model` | Show the active model (`/providers edit <name> --model <m>` changes it) |
| `/status` | Show daemon status |
| `/export` | Export transcript |
| `/clear` | Clear on-screen transcript |
| `/commands [collapse\|expand]` | Browse the chat's blocks, or fold or unfold them all |
| `/setups` | Servers waiting for setup |
| `/tasks` | What JARVIS is doing now |
| `/attach [path\|clear]` | Attach an image or PDF to the next message: no path opens a file picker (folders, images and PDFs under `~`); `clear` drops what is attached. Attached files show on a line above the input and go with the next message, not with a command |
| `/quit` | Quit |

Session commands (work in all modes — CLI/voice/socket/TUI, handled by
`jarvis/runtime/session_commands.py`): `/new`, `/sessions`, `/switch`,
`/rename <name>`, `/delete`. (Output mode is switched with the `jarvis text` /
`jarvis voice` CLI subcommands or the Output mode setting in F2 — there are no
`/voice`/`/text` slash commands.)

Full list in `jarvis/tui/slash_commands_doc.py`; handler in `jarvis/runtime/session_commands.py`.

---

## Modals

**`config_modal.py`** — Tabbed settings sheet:
- **Settings tab**: editable runtime settings (confirmation mode/timeout, RAG top-k & min score, max goals, history reset, wake chime path, output mode, log level) — Save persists them
- **Providers tab**: list, add, edit, remove LLM providers; changes persist to `~/.config/jarvis/providers.json`

**`provider_modal.py`** — Provider add/edit form; pushed from config_modal Providers tab.

**`setup_form.py`** — The setup form (#254): every setting of one server on one screen, with a review step before saving. The TUI shows it in a modal when a server is waiting for setup; `jarvis setups fill` draws the same form under the prompt.

**`setups_view.py`** — Servers waiting for setup (F3 or `/setups`): Enter opens the form, C cancels the setup. The status bar counts them.

**`confirmations_panel.py`** — Under the session list (#235): pending confirmations (id, each task's command, age, chat and request) and the last 50 resolved with their outcome (approved, partial, denied, no answer) and time. Decides through the same `io.apply_confirmation_decision` as jarvis-app and `jarvis confirm`, and follows `ConfirmationManager.on_change`, so a decision made anywhere shows at once. The history is kept in `$JARVIS_DATA_DIR/confirmation_history.json`.

**`confirm_modal.py`** — Tool-level action confirmation dialog: shows the full command each tool will run (not just the tool name, #186); Allow/Deny via Y/N or buttons, Esc = Deny. Integrates with `ConfirmationManager` via the TUI callback.

---

## Implementation Notes

- Voice is disabled in TUI mode (screen is the primary interface)
- User input goes through `EventMerger` same as CLI/socket — behavior is identical
- `lifecycle.py` registers TUI-specific callbacks (output rendering, confirmation modal, slash command intercept) during startup
- The status bar (`status_bar.py`) reads `last_prompt_tokens` from the active provider for the `ctx:` display (`/context` additionally shows completion tokens); `LLM_CONTEXT_WINDOW` sets the denominator (0 = show raw count only)

---

## Changelog — corrected claims

*2026-07-22:* install name corrected to `project-jarvis[tui]`; launch is `jarvis tui` only; sidebar drawn on the left, output uses Rich markup; status bar order corrected (no "mode" element; only prompt tokens read); Settings tab is an editor, not a viewer; `/voice`/`/text` removed (CLI subcommands, not slash commands); slash commands split into TUI-only vs all-mode session commands; Ctrl+N/Ctrl+D/Ctrl+Q bindings added; confirm modal shows full command lines (#186).
