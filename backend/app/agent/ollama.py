import asyncio
import json
import math
import os
import re
from time import monotonic

from ..observability import ModelRuntime

import httpx

from ..gateway import GATEWAY
from .inference_queue import InferenceQueue

MODEL = "gemma4:31b"
MAX_RESPONSE_BYTES = 128_000


class OllamaError(RuntimeError):
    pass


class Ollama:
    model = MODEL

    def __init__(self, url: str = "http://127.0.0.1:11434"):
        origin = GATEWAY.local_ollama_origin(url)
        self.url = origin + "/api/chat"
        self.tags_url = origin + "/api/tags"
        self._connected = False
        self._status_until = 0.0
        self._probe = asyncio.Lock()
        self.embedding_url = origin + "/api/embed"
        self.embedding_model = os.getenv("INVESTMENT_EMBEDDING_MODEL", "bge-m3")
        self.inference = InferenceQueue(int(os.getenv("INVESTMENT_INFERENCE_CONCURRENCY", "1")),
                                        float(os.getenv("INVESTMENT_INFERENCE_QUEUE_TIMEOUT", "20")))
        self.context_size = int(os.getenv("INVESTMENT_OLLAMA_CONTEXT_SIZE", "12288"))
        if not 8192 <= self.context_size <= 32768:
            raise ValueError("The local context size must be between 8192 and 32768.")

    async def status(self) -> ModelRuntime:
        if monotonic() >= self._status_until:
            async with self._probe:
                if monotonic() >= self._status_until:
                    try:
                        async with httpx.AsyncClient(timeout=1, trust_env=False, follow_redirects=False) as client:
                            response = await client.get(self.tags_url)
                            self._connected = response.is_success
                    except httpx.HTTPError:
                        self._connected = False
                    self._status_until = monotonic() + 5
        queue = self.inference
        return ModelRuntime(connected=self._connected, model=self.model, embedding_model=self.embedding_model,
                            waiting=len(queue.foreground) + len(queue.background), running=queue.running,
                            capacity=queue.capacity)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if re.search(r"(?:[:_-]cloud|https?://)", self.embedding_model, re.I):
            raise OllamaError("The embedding model must be hosted locally.")
        try:
            async with self.inference.slot(), httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
                async with client.stream("POST", self.embedding_url, json={
                    "model": self.embedding_model, "input": texts, "truncate": False,
                }) as response:
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 2_000_000:
                            raise ValueError("Embedding response is too large.")
            vectors = json.loads(content)["embeddings"]
            width = len(vectors[0])
            if len(vectors) != len(texts) or not 0 < width <= 4096 or any(
                len(vector) != width or any(not math.isfinite(value) for value in vector) for vector in vectors
            ):
                raise ValueError("Invalid embeddings.")
            return vectors
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as error:
            raise OllamaError("The local embedding model is unavailable or returned invalid vectors.") from error

    async def chat(self, messages: list[dict], *, tools: list[dict] | None = None, schema: dict | None = None) -> dict:
        body = {
            "model": self.model, "stream": False, "think": False, "messages": messages,
            "options": {"temperature": 0, "num_ctx": self.context_size, "num_predict": 1200 if schema else 512},
        }
        if tools:
            body["tools"] = tools
        if schema:
            body["format"] = schema
        try:
            async with self.inference.slot(), httpx.AsyncClient(timeout=35, trust_env=False, follow_redirects=False) as client:
                async with client.stream("POST", self.url, json=body) as response:
                    if response.status_code == 404:
                        raise OllamaError(f"The local Ollama model {self.model} is unavailable.")
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > MAX_RESPONSE_BYTES:
                            raise OllamaError("Ollama returned an oversized response.")
            message = json.loads(content)["message"]
            if not isinstance(message, dict) or message.get("role") != "assistant":
                raise ValueError("Invalid Ollama message")
            return message
        except httpx.TimeoutException as error:
            raise TimeoutError("Ollama did not respond within its time budget.") from error
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            raise OllamaError("The local Ollama service is unavailable or returned an invalid response.") from error
