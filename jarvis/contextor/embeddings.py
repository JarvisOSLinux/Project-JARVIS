"""
Embedding provider for JARVIS — vectors from a llama-server run with --embedding.

These embeddings power semantic search in the vector store (RAG context
retrieval and tool discovery). The default model, nomic-embed-text v1.5, is
small (~150MB at Q8_0) and produces 768-dim vectors. It runs in its own
llama-server on ``EMBED_PORT``, started on demand like the chat model.
"""

from typing import List

from ..config import Config
from ..core.logger import get_logger
from ..llm import models, runner

logger = get_logger(__name__)

EMBED_TIMEOUT = 30.0


class LlamaEmbeddings:
    """Generate embeddings using a llama-server that JARVIS supervises."""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
    ):
        base_url = base_url or Config.EMBED_URL
        self.model = model or Config.EMBED_MODEL
        if not base_url:
            # A jarvis.conf from the Ollama days still says "nomic-embed-text",
            # which llama-server cannot load (#347).
            self.model = models.registry_embed_spec(self.model) or self.model
        self._server = (
            None
            if base_url
            else runner.get_server(self.model, Config.EMBED_PORT, embedding=True)
        )
        self.base_url = (base_url or self._server.url).rstrip("/")

        import httpx

        self._httpx = httpx
        self._dim: int | None = None
        self._ensured: bool = False
        logger.info(f"Embeddings: Using model '{self.model}' at {self.base_url}")

    @property
    def dimension(self) -> int:
        """Return embedding dimension, probing the model on first call."""
        self._ensure()
        if self._dim is None:
            probe = self.embed_single("hello")
            self._dim = len(probe)
            logger.info(f"Embeddings: Detected dimension = {self._dim}")
        return self._dim

    def _ensure(self) -> None:
        """Start the embedding server on first use, not at construction."""
        if self._ensured:
            return
        if not self.ensure_model():
            # Leave a flag so a later call can retry after the server starts.
            self._server = (
                None
                if self.base_url
                else runner.get_server(self.model, Config.EMBED_PORT, embedding=True)
            )
        self._ensured = True

    def _request(self, texts: List[str]) -> List[List[float]]:
        self._ensure()
        response = self._httpx.post(
            f"{self.base_url}/v1/embeddings",
            json={"model": self.model, "input": texts},
            timeout=EMBED_TIMEOUT,
        )
        response.raise_for_status()
        data = sorted(response.json()["data"], key=lambda d: d.get("index", 0))
        return [item["embedding"] for item in data]

    def embed_single(self, text: str) -> List[float]:
        """Embed a single text string, returning a float vector."""
        return self._request([text])[0]

    def use_model(self, spec: str) -> bool:
        """Embed with ``spec`` from now on; its server replaces the old one."""
        if self._server is None:
            logger.warning(
                f"Embeddings: EMBED_URL is a server JARVIS does not run, so it "
                f"cannot switch it to '{spec}'"
            )
            return False
        self.model = spec
        self._server = runner.get_server(spec, Config.EMBED_PORT, embedding=True)
        self._dim = None
        return self.ensure_model()

    def ensure_model(self) -> bool:
        """Start the embedding server if needed and confirm it answers."""
        try:
            if self._server is not None:
                self._server.ensure_running()
            self.embed_single("test")
            return True
        except Exception as e:
            logger.error(f"Embeddings: Availability check failed: {e}")
            return False
