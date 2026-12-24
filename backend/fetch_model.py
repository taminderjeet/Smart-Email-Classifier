import os
import sys
from pathlib import Path

from huggingface_hub import snapshot_download

MIN_WEIGHTS_BYTES = 10_000_000
DEFAULT_REPO_ID = "taminderjeet/mailxpert-email-classifier"


def main() -> None:
    """Download model weights from Hugging Face if valid weights are not already present."""
    target = Path(__file__).resolve().parent / "ai_model" / "email_classification_model"
    weights = target / "model.safetensors"

    # If real weights (>10 MB) are already present, skip downloading
    if weights.exists() and weights.stat().st_size > MIN_WEIGHTS_BYTES:
        size_mb = weights.stat().st_size / (1024 * 1024)
        print(f"Model weights already present locally ({weights}, {size_mb:.2f} MB). Skipping download.")
        sys.exit(0)

    repo_id = os.getenv("HF_MODEL_REPO", DEFAULT_REPO_ID) or DEFAULT_REPO_ID
    token = os.getenv("HF_TOKEN") or None

    target.mkdir(parents=True, exist_ok=True)
    print(f"Downloading model weights from {repo_id} into {target}...")
    snapshot_download(
        repo_id=repo_id,
        local_dir=str(target),
        token=token,
        ignore_patterns=["training_args.bin"],
    )

    if not weights.exists() or weights.stat().st_size <= MIN_WEIGHTS_BYTES:
        actual_size = weights.stat().st_size if weights.exists() else 0
        raise RuntimeError(
            f"Downloaded weights missing or too small at {weights} "
            f"(exists={weights.exists()}, size={actual_size} bytes, required > {MIN_WEIGHTS_BYTES} bytes)."
        )

    size_mb = weights.stat().st_size / (1024 * 1024)
    print(f"Model download complete ({size_mb:.2f} MB).")


if __name__ == "__main__":
    main()
