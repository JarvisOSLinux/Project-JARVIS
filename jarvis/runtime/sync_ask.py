"""Synchronous one-shot ask path and voice callback when the event loop is idle."""

from __future__ import annotations

from logging import Logger
from typing import Any, Dict

from ..config import Config
from ..core.secret_scrubber import redact_secrets, redaction_notice
from .llm_bridge import ask_llm_sync
from .output_hooks import persist_assistant_turn


def sync_ask(app: Any, logger: Logger, prompt: str) -> Dict[str, Any]:
    """Synchronous single-prompt interface for one-shot CLI usage."""
    # The same scrub as the daemon's input funnel: this path stores and sends
    # the prompt too, and would otherwise be the one way around it (#242).
    prompt, redacted = redact_secrets(prompt)
    logger.info(f"JARVIS: Processing: '{prompt}'")
    if redacted:
        app.output_manager.handle_response({"output": redaction_notice(redacted)})

    app.sessions.ensure_session()
    app.sessions.name_after(prompt)
    if app.contextor:
        app.contextor.auto_store_prompt(
            prompt,
            session_id=app.sessions.current_id,
        )

    app.goals.add_goal(prompt)
    if app.llm is None:
        response = {"output": "No LLM provider is configured. Add one with `jarvis providers add`."}
    else:
        app.llm.switch_mode("root")
    context = app._build_root_context(new_input=prompt)

    response = ask_llm_sync(app, logger, context, tag="ask")
    parsed = app.task_parser.parse(response)

    if "error" in parsed:
        result = {"output": "I had trouble processing that. Could you try again?"}
    elif parsed["action"] == "respond":
        result = {"output": parsed["output"]}
    else:
        result = {"output": f"Action: {parsed.get('action', 'unknown')}"}

    app.output_manager.handle_response(result)
    if "error" not in parsed and parsed.get("action") == "respond":
        persist_assistant_turn(app, result.get("output", ""))

    if Config.RESET_HISTORY_AFTER_RESPONSE:
        app.llm.reset_history()

    return result


def handle_voice_command(app: Any, logger: Logger, text: str) -> dict:
    """Voice callback: inject into event loop when running, else sync_ask."""
    if app._running and app.events._running:
        app.events.inject_user_input(text)
        return {}
    return sync_ask(app, logger, text)
