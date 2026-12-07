"""HF code embedding function. Heavy imports allowed here."""
import os

def _maybe_enable_amd_wsl2_gpu():
    """Set HSA_ENABLE_DXG_DETECTION=1 if running on WSL2 with AMD GPU exposed via /dev/dxg."""
    if os.path.exists('/dev/dxg') and 'HSA_ENABLE_DXG_DETECTION' not in os.environ:
        os.environ['HSA_ENABLE_DXG_DETECTION'] = '1'

_maybe_enable_amd_wsl2_gpu()

# Before any import that can pull in huggingface_hub: it reads the offline
# and telemetry variables once, at import.
from engine import offline

# Decided once: the same answer sets the environment here and chooses how the
# model is loaded below.
_OFFLINE = offline.apply()

import psutil

from chromadb.utils.embedding_functions import EmbeddingFunction

_CODERANK_QUERY_PREFIX = "Represent this query for searching relevant code: "

# Global cache for the embedding model
_EMB_MODEL_CACHE = {}

# Device the model actually loaded on, recorded at load (for `doctor`).
_DEVICE_INFO = {}


def _describe_device(device) -> dict:
    """{"device": "cuda:0", "name": "<GPU name>"} for a torch device. The
    name is None when torch offers none (cpu, mps)."""
    name = None
    if device.type == "cuda":
        try:
            import torch
            name = torch.cuda.get_device_name(device)
        except Exception:
            pass
    return {"device": str(device), "name": name}


def device_info() -> dict:
    """Device of the loaded model, or {} if no model has loaded yet."""
    return dict(_DEVICE_INFO)


def _load(model_name, device):
    from sentence_transformers import SentenceTransformer
    revision = offline.MODEL_REVISIONS.get(model_name)
    if revision is None:
        # No pinned revision: never run the model repo's own code.
        return SentenceTransformer(model_name, device=device)
    from huggingface_hub import snapshot_download
    try:
        # Resolve the pinned snapshot here and load it as a plain directory.
        # Passing the repo name instead would leave part of the load
        # unpinned: the model's own from_pretrained drops `revision` and
        # fetches the weights from the repo's main branch. token=False: the
        # model is public, so no account token is sent with the download.
        path = snapshot_download(
            model_name, revision=revision, cache_dir=offline.hub_cache_dir(),
            local_files_only=_OFFLINE, token=False)
        return SentenceTransformer(path, trust_remote_code=True,
                                   local_files_only=True, device=device)
    except Exception as e:
        if not _OFFLINE:
            raise
        # "Cached" only means every file is present. A damaged one would
        # otherwise fail the same way on every start, offline, forever.
        model_dir = offline.model_cache_dir(model_name)
        raise RuntimeError(
            f"the cached copy of {model_name} could not be loaded "
            f"({type(e).__name__}: {e}). To download it again, delete "
            f"{model_dir}; the next daemon start then fetches it, and "
            f"needs network access for that.") from e


class HFCodeEmbeddingFunction(EmbeddingFunction):
    def __init__(self, model_name, device=None):
        self.model_name = model_name

        if model_name in _EMB_MODEL_CACHE:
            self._st_model = _EMB_MODEL_CACHE[model_name]
            return

        print(f"Loading model: {model_name}")
        st_model = _load(model_name, device)
        st_model.max_seq_length = 512
        print(f"  Device: {st_model.device}")
        _DEVICE_INFO.update(_describe_device(st_model.device))
        self._st_model = st_model
        _EMB_MODEL_CACHE[model_name] = st_model

    def _choose_safe_batch_size(self, max_batch=64, safety_margin_gb=2.0):
        try:
            avail = psutil.virtual_memory().available / 1e9
        except Exception:
            avail = 4.0

        batch = max_batch
        while batch > 1:
            needed = 1.2 + batch * 0.18
            if needed + safety_margin_gb < avail:
                return batch
            batch //= 2
        return 1

    def embed(self, texts, show_progress=False):
        """Embed texts for indexing (no query prefix)."""
        if isinstance(texts, str):
            texts = [texts]

        batch_size = self._choose_safe_batch_size()
        print(f"Embedding batch size: {batch_size}")
        return self._st_model.encode(
            texts,
            batch_size=batch_size,
            show_progress_bar=show_progress,
            convert_to_numpy=True,
        )

    def __call__(self, texts):
        """Called by ChromaDB at query time — adds query prefix."""
        if isinstance(texts, str):
            texts = [texts]
        prefixed = [_CODERANK_QUERY_PREFIX + t for t in texts]
        return self._st_model.encode(prefixed, convert_to_numpy=True)
