"""Embedding providers. Kept separate from the LLM abstraction on purpose (ADR-004/ADR-011)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import threading
import unicodedata
from typing import Any, Protocol

from knowledge_hub.config import Settings

log = logging.getLogger(__name__)


class EmbeddingError(Exception):
    pass


class EmbeddingProvider(Protocol):
    provider: str
    model_name: str
    dimensions: int

    @property
    def version(self) -> str: ...

    async def load(self) -> None: ...

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


def validate_vectors(vectors: list[list[float]], dimensions: int) -> list[list[float]]:
    for vector in vectors:
        if len(vector) != dimensions:
            raise EmbeddingError(f"embedding has {len(vector)} dimensions, expected {dimensions}")
        if not all(math.isfinite(x) for x in vector):
            raise EmbeddingError("embedding contains non-finite values")
        if not any(vector):
            raise EmbeddingError("embedding is all zeros")
    return vectors


def cpu_quota(default: int | None = None) -> int:
    """CPUs available to this process, honouring a cgroup v2 quota (Docker ``cpus:``)."""
    try:
        with open("/sys/fs/cgroup/cpu.max") as fh:
            quota, period = fh.read().split()[:2]
        if quota != "max":
            return max(1, math.ceil(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return default or os.cpu_count() or 1


class BgeM3Provider:
    """Dense BGE-M3 embeddings computed locally with sentence-transformers (CPU by default)."""

    provider = "local"

    def __init__(self, settings: Settings) -> None:
        self.model_name = settings.embeddings_model
        self.dimensions = settings.embeddings_dimensions
        self._device = settings.embeddings_device
        self._batch_size = settings.embeddings_batch_size
        self._max_seq_length = settings.embeddings_max_seq_length
        self._cache_dir = settings.embeddings_cache_dir
        self._revision = settings.embeddings_revision
        self._threads = settings.embeddings_threads
        self._model: Any = None
        self._version = ""
        self._load_lock = threading.Lock()
        self._encode_lock = asyncio.Lock()  # one encode at a time: bounds RAM and CPU use

    @property
    def version(self) -> str:
        return self._version

    def _load_sync(self) -> None:
        with self._load_lock:
            if self._model is not None:
                return
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise EmbeddingError(
                    "sentence-transformers is not installed (install the 'local-embeddings' extra)"
                ) from exc
            import torch

            # torch sizes its thread pool from the host's cores; inside a CPU-limited container that
            # oversubscribes the quota and is slower.
            threads = self._threads or cpu_quota()
            torch.set_num_threads(threads)
            log.info(
                "loading embedding model", extra={"model": self.model_name, "device": self._device, "threads": threads}
            )
            model = SentenceTransformer(
                self.model_name, device=self._device, cache_folder=self._cache_dir, revision=self._revision
            )
            model.max_seq_length = self._max_seq_length
            get_dims = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
            dims = get_dims()
            if dims != self.dimensions:
                raise EmbeddingError(f"{self.model_name} produces {dims} dimensions, configured {self.dimensions}")
            self._version = self._resolve_version()
            self._model = model
            log.info("embedding model loaded", extra={"model": self.model_name, "version": self._version})

    def _resolve_version(self) -> str:
        """The exact Hugging Face snapshot (commit hash) in use, so vectors are traceable to it."""
        if self._revision and len(self._revision) == 40:
            return self._revision
        try:
            from huggingface_hub import snapshot_download

            path = snapshot_download(
                self.model_name, revision=self._revision, local_files_only=True, cache_dir=self._cache_dir
            )
        except Exception:  # noqa: BLE001 - local path or unknown cache layout
            return self._revision or ""
        return path.rstrip("/").rsplit("/", 1)[-1]

    async def load(self) -> None:
        await asyncio.to_thread(self._load_sync)

    def _encode(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(
            texts,
            batch_size=self._batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return [v.astype(float).tolist() for v in vectors]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        await self.load()
        async with self._encode_lock:
            vectors = await asyncio.to_thread(self._encode, texts)
        return validate_vectors(vectors, self.dimensions)

    async def embed_query(self, text: str) -> list[float]:
        return (await self.embed_documents([text]))[0]


class FakeEmbeddingProvider:
    """Deterministic lexical embeddings (hashed word features). For tests and keyless runs only."""

    provider = "fake"
    model_name = "hashing-bow"

    def __init__(self, dimensions: int = 1024) -> None:
        self.dimensions = dimensions

    @property
    def version(self) -> str:
        return "1"

    async def load(self) -> None:
        return None

    def _vector(self, text: str) -> list[float]:
        text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode("ascii")
        vec = [0.0] * self.dimensions
        for word in re.findall(r"[a-z0-9]{3,}", text):
            stem = word[:7]  # crude stemming so "agents"/"agent" share a feature
            digest = hashlib.blake2b(stem.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            vec[index] += 1.0 if digest[4] % 2 == 0 else -1.0
        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0:
            vec[0] = 1.0
            return vec
        return [x / norm for x in vec]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return validate_vectors([self._vector(t) for t in texts], self.dimensions)

    async def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    if settings.embeddings_provider == "fake":
        return FakeEmbeddingProvider(settings.embeddings_dimensions)
    return BgeM3Provider(settings)
