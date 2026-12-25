"""Provider pool with automatic failover.

Implements ``BaseLLMProvider`` so the rest of JARVIS (chat.py, LLM)
sees a single provider.  Internally walks a priority-ordered list and
fails over on errors:

- 429 (rate limit)    → cooldown 60 s
- 402 (quota)         → cooldown 1 hour
- 401/403 (auth)      → permanent error
- 5xx / timeout       → cooldown 30 s

Cooled-down providers restore automatically when their timer expires.

Given a ``reload`` callable, the pool asks it before each call whether the
provider list changed (``providers.json`` is edited by the TUI, the CLI and the
app while JARVIS runs) and swaps in the new list. A provider whose settings are
unchanged keeps its entry, so its cooldown and failure count survive an edit
to another one.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Optional

from ..core.logger import get_logger
from .base import BaseLLMProvider

logger = get_logger(__name__)

COOLDOWN_RATE_LIMIT = 60
COOLDOWN_QUOTA = 3600
COOLDOWN_SERVER_ERROR = 30
COOLDOWN_NETWORK = 30


_this_thread = threading.local()


@contextmanager
def unrecorded() -> Iterator[None]:
    """Calls made inside leave the pool's model and token counts as they were.

    The rolling summary runs on a thread of its own beside the call whose
    counts /context and /status read.
    """
    _this_thread.unrecorded = True
    try:
        yield
    finally:
        _this_thread.unrecorded = False


class NoVisionProviderError(RuntimeError):
    """No vision-capable provider is configured or currently available."""


@dataclass
class ProviderEntry:
    """A provider in the pool with runtime state."""

    provider: BaseLLMProvider
    name: str
    status: str = "active"
    cooldown_until: Optional[datetime] = None
    failure_count: int = 0
    last_error: Optional[str] = None
    vision: bool = False
    # What the entry was built from; an entry whose settings did not change
    # survives a reload with its state.
    fingerprint: str = ""


class ProviderPool(BaseLLMProvider):
    """Failover pool — tries providers in list order, skipping unavailable ones."""

    def __init__(
        self,
        entries: List[ProviderEntry],
        reload: Optional[Callable[[], Optional[List[ProviderEntry]]]] = None,
    ) -> None:
        if not entries:
            raise ValueError("ProviderPool requires at least one provider")
        super().__init__(entries[0].provider.model)
        self._entries = entries
        self._reload = reload
        self._reload_lock = threading.Lock()

    def refresh(self) -> None:
        """Take up a changed provider list, keeping the state of unchanged entries."""
        if self._reload is None:
            return
        with self._reload_lock:
            fresh = self._reload()
            if fresh is None:
                return
            kept = {(e.name, e.fingerprint): e for e in self._entries if e.fingerprint}
            self._entries = [kept.get((e.name, e.fingerprint), e) for e in fresh]
            if self._entries:
                self.model = self._entries[0].provider.model
            names = ", ".join(e.name for e in self._entries) or "none"
            logger.info(f"Provider list changed; now: {names}")

    def _none_configured(self) -> RuntimeError:
        return RuntimeError(
            "No LLM provider is configured. Add one with /providers add or in "
            "Settings (F2); JARVIS uses it from the next message."
        )

    def chat(self, messages: List[Dict[str, str]], require_vision: bool = False) -> str:
        self.refresh()
        if not self._entries:
            raise self._none_configured()
        now = datetime.now()
        self._restore_cooled_down(now)

        if require_vision and not any(e.vision for e in self._entries):
            raise NoVisionProviderError(
                "No vision-capable provider configured. Add one with: "
                "jarvis providers add --type llamacpp --model ggml-org/gemma-3-4b-it-GGUF --vision"
            )

        errors: List[tuple[str, str]] = []
        for entry in self._entries:
            if entry.status != "active":
                continue
            if require_vision and not entry.vision:
                continue
            try:
                result = entry.provider.chat(messages)
                if not getattr(_this_thread, "unrecorded", False):
                    self.model = entry.provider.model
                    self.last_prompt_tokens = entry.provider.last_prompt_tokens
                    self.last_completion_tokens = entry.provider.last_completion_tokens
                if entry.failure_count > 0:
                    logger.info(f"Provider '{entry.name}' recovered")
                    entry.failure_count = 0
                return result
            except Exception as e:
                entry.failure_count += 1
                entry.last_error = str(e)
                self._classify_and_mark(entry, e, now)
                errors.append((entry.name, str(e)))
                if len(self._entries) > 1:
                    logger.warning(
                        f"Provider '{entry.name}' failed ({entry.status}), "
                        f"trying next"
                    )

        if require_vision:
            raise NoVisionProviderError(
                "No vision-capable provider available:\n" + self._status_lines_text(now)
            )
        raise RuntimeError(
            "All LLM providers are unavailable:\n" + self._status_lines_text(now)
        )

    def embed(self, texts: List[str]) -> List[List[float]]:
        self.refresh()
        if not self._entries:
            raise self._none_configured()
        now = datetime.now()
        self._restore_cooled_down(now)

        errors: List[tuple[str, str]] = []
        unsupported = 0
        for entry in self._entries:
            if entry.status != "active":
                continue
            try:
                result = entry.provider.embed(texts)
                if entry.failure_count > 0:
                    logger.info(f"Provider '{entry.name}' recovered")
                    entry.failure_count = 0
                return result
            except NotImplementedError:
                unsupported += 1
                continue
            except Exception as e:
                entry.failure_count += 1
                entry.last_error = str(e)
                self._classify_and_mark(entry, e, now)
                errors.append((entry.name, str(e)))
                if len(self._entries) > 1:
                    logger.warning(
                        f"Provider '{entry.name}' failed embeddings "
                        f"({entry.status}), trying next"
                    )

        if unsupported and not errors:
            raise NotImplementedError(
                "No active provider in the pool supports embeddings"
            )

        raise RuntimeError(
            "All LLM providers are unavailable for embeddings:\n"
            + self._status_lines_text(now)
        )

    def stream_chat(self, messages: List[Dict[str, str]]) -> Iterator[str]:
        """Stream with failover — but only before any chunk has been yielded.

        Once a provider has yielded at least one chunk, a mid-stream error
        cannot be silently retried on another provider without risking
        duplicated/garbled output, so it propagates instead of failing over.
        """
        self.refresh()
        if not self._entries:
            raise self._none_configured()
        now = datetime.now()
        self._restore_cooled_down(now)

        errors: List[tuple[str, str]] = []
        for entry in self._entries:
            if entry.status != "active":
                continue
            try:
                gen = entry.provider.stream_chat(messages)
                first_chunk = next(gen)
            except StopIteration:
                self.model = entry.provider.model
                return
            except Exception as e:
                entry.failure_count += 1
                entry.last_error = str(e)
                self._classify_and_mark(entry, e, now)
                errors.append((entry.name, str(e)))
                if len(self._entries) > 1:
                    logger.warning(
                        f"Provider '{entry.name}' failed to start streaming "
                        f"({entry.status}), trying next"
                    )
                continue

            self.model = entry.provider.model
            if entry.failure_count > 0:
                logger.info(f"Provider '{entry.name}' recovered")
                entry.failure_count = 0

            yield first_chunk
            yield from gen
            self.last_prompt_tokens = entry.provider.last_prompt_tokens
            self.last_completion_tokens = entry.provider.last_completion_tokens
            return

        raise RuntimeError(
            "All LLM providers are unavailable:\n" + self._status_lines_text(now)
        )

    def _status_lines_text(self, now: datetime) -> str:
        status_lines = []
        for entry in self._entries:
            line = f"  {entry.name}: {entry.status}"
            if entry.cooldown_until and entry.status in ("cooldown", "exhausted"):
                remaining = max(0, (entry.cooldown_until - now).total_seconds())
                line += f" (retry in {int(remaining)}s)"
            if entry.last_error:
                line += f" — {entry.last_error}"
            status_lines.append(line)
        return "\n".join(status_lines)

    def is_available(self) -> bool:
        self.refresh()
        self._restore_cooled_down(datetime.now())
        return any(e.status == "active" for e in self._entries)

    def get_status(self) -> List[Dict[str, Any]]:
        """Status of all providers — for TUI status bar and settings modal."""
        self.refresh()
        now = datetime.now()
        self._restore_cooled_down(now)
        result = []
        for entry in self._entries:
            info: Dict[str, Any] = {
                "name": entry.name,
                "model": entry.provider.model,
                "status": entry.status,
                "failure_count": entry.failure_count,
            }
            if entry.cooldown_until and entry.status in ("cooldown", "exhausted"):
                remaining = max(0, (entry.cooldown_until - now).total_seconds())
                info["cooldown_remaining"] = int(remaining)
            if entry.last_error:
                info["last_error"] = entry.last_error
            result.append(info)
        return result

    @property
    def active_provider_name(self) -> Optional[str]:
        """Name of the first active provider, or None if all are down."""
        for entry in self._entries:
            if entry.status == "active":
                return entry.name
        return None

    @property
    def entries(self) -> List[ProviderEntry]:
        return list(self._entries)

    def _restore_cooled_down(self, now: datetime) -> None:
        for entry in self._entries:
            if entry.status in ("cooldown", "exhausted") and entry.cooldown_until:
                if now >= entry.cooldown_until:
                    logger.info(f"Provider '{entry.name}' cooldown expired, restoring")
                    entry.status = "active"
                    entry.cooldown_until = None

    def _classify_and_mark(
        self, entry: ProviderEntry, error: Exception, now: datetime
    ) -> None:
        status_code = self._extract_status_code(error)

        if status_code == 429:
            entry.status = "cooldown"
            entry.cooldown_until = now + timedelta(seconds=COOLDOWN_RATE_LIMIT)
        elif status_code == 402:
            entry.status = "exhausted"
            entry.cooldown_until = now + timedelta(seconds=COOLDOWN_QUOTA)
        elif status_code in (401, 403):
            entry.status = "error"
        elif status_code and status_code >= 500:
            entry.status = "cooldown"
            entry.cooldown_until = now + timedelta(seconds=COOLDOWN_SERVER_ERROR)
        else:
            entry.status = "cooldown"
            entry.cooldown_until = now + timedelta(seconds=COOLDOWN_NETWORK)

    @staticmethod
    def _extract_status_code(error: Exception) -> Optional[int]:
        if hasattr(error, "response") and hasattr(error.response, "status_code"):
            return error.response.status_code

        error_str = str(error)
        for code in (429, 402, 401, 403, 500, 502, 503, 504):
            if str(code) in error_str:
                return code

        return None
