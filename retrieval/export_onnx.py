"""One-time ONNX preparation (needs the ``export`` dependency group: torch CPU, optimum).

* bge-large-en-v1.5: the official ``onnx/model.onnx`` (FP32) is converted to FP16.
* bge-reranker-v2-m3: no official ONNX exists, so the pinned ``model.safetensors`` is exported
  (FP32; the weights exceed the 2 GB protobuf limit so they use external data) and converted to
  FP16. ``trust_remote_code`` is never used and weights are read from safetensors only.

Digests of every derived file are written to ``models.lock.json`` and verified at load time.
Usage:  python -m retrieval.export_onnx
"""

from __future__ import annotations

from pathlib import Path

from retrieval import model_fetch as mf


def _fp16(src: Path, dst: Path) -> None:
    """FP32 -> FP16 with ONNX Runtime's converter.

    ``onnxconverter-common`` produced graphs that ONNX Runtime refused to load (Cast type
    mismatch), so it is not used. Stale ``value_info`` is dropped so types are re-inferred, and
    shape inference is skipped because it would serialise the >2 GB FP32 model.
    """
    import onnx
    from onnxruntime.transformers.float16 import convert_float_to_float16

    model = onnx.load(str(src))  # loads external data too
    del model.graph.value_info[:]
    onnx.save(
        convert_float_to_float16(model, keep_io_types=True, disable_shape_infer=True), str(dst)
    )


def export_embedder() -> None:
    d = mf.MODELS_DIR / "bge-large-en-v1.5" / "onnx"
    _fp16(d / "model.onnx", d / "model.fp16.onnx")
    mf.record_derived("bge-large-en-v1.5", [d / "model.fp16.onnx"], "onnxruntime fp16")


def reconvert_reranker_fp16() -> None:
    """Re-run only the FP16 step from the existing FP32 export (no re-tracing)."""
    out = mf.MODELS_DIR / "bge-reranker-v2-m3" / "onnx"
    _fp16(out / "model.fp32.onnx", out / "model.fp16.onnx")
    files = [out / "model.fp16.onnx", out / "model.fp32.onnx", out / "model.fp32.onnx.data"]
    mf.record_derived("bge-reranker-v2-m3", files, "torch.onnx opset17 + onnxruntime fp16")


def export_reranker() -> None:
    import shutil

    import onnx
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    src = mf.MODELS_DIR / "bge-reranker-v2-m3"
    out = src / "onnx"
    shutil.rmtree(out, ignore_errors=True)
    raw = out / "_raw"
    raw.mkdir(parents=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        src, local_files_only=True, use_safetensors=True, trust_remote_code=False
    ).eval()
    tok = AutoTokenizer.from_pretrained(src, local_files_only=True, trust_remote_code=False)
    enc = tok([("what is a tier", "a tier is a plan level")] * 2, return_tensors="pt", padding=True)
    with torch.no_grad():
        torch.onnx.export(
            model,
            (enc["input_ids"], enc["attention_mask"]),
            str(raw / "model.onnx"),
            input_names=["input_ids", "attention_mask"],
            output_names=["logits"],
            dynamic_axes={
                "input_ids": {0: "batch", 1: "seq"},
                "attention_mask": {0: "batch", 1: "seq"},
                "logits": {0: "batch"},
            },
            opset_version=17,
            dynamo=False,
        )
    # consolidate the exporter's per-tensor external files into one data file
    fp32 = out / "model.fp32.onnx"
    onnx.save(
        onnx.load(str(raw / "model.onnx")),
        str(fp32),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location="model.fp32.onnx.data",
        size_threshold=1024,
    )
    shutil.rmtree(raw)
    _fp16(fp32, out / "model.fp16.onnx")
    files = [out / "model.fp16.onnx", fp32, out / "model.fp32.onnx.data"]
    mf.record_derived("bge-reranker-v2-m3", files, "torch.onnx opset17 + onnxruntime fp16")


if __name__ == "__main__":
    import sys

    which = sys.argv[1:] or ["embedder", "reranker"]  # or: reranker-fp16 (convert only)
    if "embedder" in which:
        export_embedder()
    if "reranker" in which:
        export_reranker()
    if "reranker-fp16" in which:
        reconvert_reranker_fp16()
    print("exported")
