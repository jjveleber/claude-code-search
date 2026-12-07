"""Local-only guard for the embedding model. Stdlib only: apply() must run
before huggingface_hub is imported, which reads these variables once, at
import."""
from __future__ import annotations

import os
from pathlib import Path

# The Hub commit each model is loaded at. The model needs
# trust_remote_code=True, so this hash is what fixes the Python that runs:
# CodeRankEmbed's auto_map names modeling_hf_nomic_bert.py in its own repo,
# and the model is loaded from the snapshot directory of this commit. No
# second repo is involved. A model without an entry here never gets
# trust_remote_code.
MODEL_REVISIONS = {
    "nomic-ai/CodeRankEmbed": "3c4b60807d71f79b43f3c4363786d9493691f8b1",
}
DEFAULT_MODEL = "nomic-ai/CodeRankEmbed"

# Everything sentence-transformers fetches for the model on a first download.
# All of it must be present before the process is taken offline, so an
# interrupted download is resumed rather than left broken.
_MODEL_FILES = (
    "modules.json",
    "config.json",
    "config_sentence_transformers.json",
    "sentence_bert_config.json",
    "1_Pooling/config.json",
    "configuration_hf_nomic_bert.py",
    "modeling_hf_nomic_bert.py",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
)


def hub_cache_dir() -> Path:
    """Where the model is kept: the Hugging Face hub cache. Same variables
    and precedence as huggingface_hub, except that a variable set to the
    empty string counts as unset (huggingface_hub would resolve it against
    the working directory). The model is downloaded to and loaded from this
    directory explicitly, so detection and loading cannot disagree."""
    def expand(p):
        return os.path.expanduser(os.path.expandvars(p))
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if os.environ.get(var):
            return Path(expand(os.environ[var]))
    hf_home = os.environ.get("HF_HOME") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join("~", ".cache"),
        "huggingface")
    return Path(expand(hf_home)) / "hub"


def model_cache_dir(model: str = DEFAULT_MODEL) -> Path:
    return hub_cache_dir() / ("models--" + model.replace("/", "--"))


def is_cached(model: str = DEFAULT_MODEL) -> bool:
    """True when the pinned snapshot of `model` is complete on disk. Reads
    the filesystem only."""
    revision = MODEL_REVISIONS.get(model)
    if revision is None:
        return False
    snapshot = model_cache_dir(model) / "snapshots" / revision
    # Snapshot entries are symlinks to blobs; exists() follows them, so a
    # blob that was never completed counts as missing.
    return all((snapshot / f).exists() for f in _MODEL_FILES)


def apply() -> bool:
    """Turn Hugging Face telemetry off, and take the process offline once the
    model is cached. Returns whether the process is now offline."""
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if is_cached():
        os.environ["HF_HUB_OFFLINE"] = "1"
        return True
    return False
