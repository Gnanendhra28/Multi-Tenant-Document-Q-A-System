"""Process isolation gives pair inference a hard timeout and bounds model lifetime."""
import json
from pathlib import Path
import sys


def _resolve_model_arg(raw: str) -> str:
    candidate = Path(raw)
    if candidate.exists():
        return str(candidate.resolve(strict=True))
    return raw


def main():
    import torch  # type: ignore[import-not-found]  # Optional HuggingFace CPU reranking dependency (subprocess only)
    from transformers import AutoModelForSequenceClassification, AutoTokenizer  # type: ignore[import-not-found]  # Optional HuggingFace CPU reranking dependency

    model_ref = _resolve_model_arg(sys.argv[1])
    tokenizer = AutoTokenizer.from_pretrained(model_ref, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        model_ref, local_files_only=True, use_safetensors=True
    ).eval()
    pairs = json.load(sys.stdin)
    scores: list[float] = []
    torch.set_num_threads(2)
    with torch.inference_mode():
        for i in range(0, len(pairs), 8):
            batch = tokenizer(pairs[i : i + 8], padding=True, truncation=True, max_length=512, return_tensors="pt")
            logits = model(**batch).logits
            if logits.ndim == 2 and logits.shape[-1] > 1:
                batch_scores = logits[:, -1].tolist()
            else:
                batch_scores = logits.squeeze(-1).tolist()
            if isinstance(batch_scores, float):
                batch_scores = [batch_scores]
            scores.extend(float(s) for s in batch_scores)
    print(json.dumps(scores))


if __name__ == "__main__":
    main()
