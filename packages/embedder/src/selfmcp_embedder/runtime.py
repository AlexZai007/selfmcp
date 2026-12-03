"""Model runtimes behind the embedder server (ARCH §3.8; ADR 0050 #6, ADR 0052).

- ``OnnxE5Runtime``: int8 ONNX ``multilingual-e5-small`` from a local folder (``model.onnx``
  + ``tokenizer.json``). Imports ``onnxruntime``/``tokenizers``/``numpy`` (the ``model``
  extra) only when built, so the server, its tests and the app image never load them.
  Weights are not shipped: whether this process runs at all on a 2 GB host waits for the
  B2 measurement (WS-V #8).
- ``HashRuntime``: deterministic feature-hashing vectors with the same dimension, for tests
  and for exercising the wire end to end without a model. Never a production default.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import re
from pathlib import Path
from typing import Any, Protocol

from selfmcp_core.contracts.semantic import EMBED_DIM, EMBED_MODEL_DEFAULT, EmbedKind

_WORD = re.compile(r"\w+", re.UNICODE)


class ModelMissing(RuntimeError):
    pass


class Runtime(Protocol):
    @property
    def model_id(self) -> str: ...
    @property
    def dim(self) -> int: ...
    def embed(self, texts: list[str], kind: EmbedKind) -> list[list[float]]: ...


def _l2(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else v


class HashRuntime:
    """Bag of words hashed into ``dim`` buckets, L2-normalised (cosine == dot)."""

    def __init__(self, dim: int = EMBED_DIM, model_id: str = "hash-test") -> None:
        self._dim = dim
        self._model_id = model_id

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self._dim
            for w in _WORD.findall(t.lower()):
                h = int.from_bytes(hashlib.sha256(w.encode()).digest()[:4], "big")
                v[h % self._dim] += 1.0
            out.append(_l2(v))
        return out


class OnnxE5Runtime:
    """e5 conventions: ``"query: "``/``"passage: "`` prefixes, mean pooling, L2 norm."""

    MAX_TOKENS = 256

    def __init__(self, model_dir: Path, *, model_id: str = EMBED_MODEL_DEFAULT,
                 threads: int = 1) -> None:
        onnx_path, tok_path = model_dir / "model.onnx", model_dir / "tokenizer.json"
        if not onnx_path.is_file() or not tok_path.is_file():
            raise ModelMissing(f"model files not found in {model_dir}")
        try:  # by name: the extra is not installed where the type checker runs
            np = importlib.import_module("numpy")
            ort = importlib.import_module("onnxruntime")
            Tokenizer = importlib.import_module("tokenizers").Tokenizer
        except ImportError as e:  # the ``model`` extra is not installed
            raise ModelMissing("model runtime not installed (extra 'model')") from e
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        self._np: Any = np
        self._session: Any = ort.InferenceSession(str(onnx_path), opts,
                                                  providers=["CPUExecutionProvider"])
        self._tok: Any = Tokenizer.from_file(str(tok_path))
        self._tok.enable_truncation(self.MAX_TOKENS)
        self._tok.enable_padding()
        self._inputs = {i.name for i in self._session.get_inputs()}
        out = self._session.get_outputs()[0].shape
        self._dim = int(out[-1]) if isinstance(out[-1], int) else EMBED_DIM
        self._model_id = model_id

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dim(self) -> int:
        return self._dim

    # needs the weights (B2): never runs in tests
    def embed(self, texts: list[str], kind: EmbedKind) -> list[list[float]]:  # pragma: no cover
        np = self._np
        enc = self._tok.encode_batch([f"{kind}: {t}" for t in texts])
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self._session.run(None, feed)[0]
        m = mask[..., None].astype(hidden.dtype)
        pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
        norm = np.linalg.norm(pooled, axis=1, keepdims=True)
        return (pooled / np.clip(norm, 1e-12, None)).astype(float).tolist()  # type: ignore[no-any-return]


def rss_mb() -> int | None:
    """Resident set size of this process (Linux ``/proc``; None elsewhere)."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None
