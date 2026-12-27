# -*- coding: utf-8 -*-
"""Generate .cache/models/asr_models_local.json manifest (with sizes + SHA256) for a downloaded sherpa-onnx model dir.

Usage:
  .venv\\Scripts\\python.exe scripts/setup_asr_model.py --dir .cache/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _find_one(model_dir: Path, patterns: list[str]) -> Path:
    for pat in patterns:
        hits = sorted(model_dir.glob(pat))
        if hits:
            return hits[0]
    raise FileNotFoundError(f"Cannot find any of {patterns} inside {model_dir}")


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(model_dir: Path, out_path: Path) -> Path:
    model_dir = model_dir.resolve()
    enc = _find_one(model_dir, ["encoder-epoch-99-avg-1.int8.onnx", "encoder*.int8.onnx", "encoder*.onnx"])
    dec = _find_one(model_dir, ["decoder-epoch-99-avg-1.int8.onnx", "decoder*.int8.onnx", "decoder*.onnx"])
    joi = _find_one(model_dir, ["joiner-epoch-99-avg-1.int8.onnx", "joiner*.int8.onnx", "joiner*.onnx"])
    tok = _find_one(model_dir, ["tokens.txt"])

    all_files = sorted(set([enc, dec, joi, tok]))
    files_meta = {}
    for fp in all_files:
        if fp.suffix.lower() in (".onnx", ".txt"):
            files_meta[fp.name] = {"path": str(fp), "size": fp.stat().st_size, "sha256": _sha256(fp)}

    manifest = {
        "name": model_dir.name,
        "source_url": "local-setup",
        "dir": str(model_dir),
        "encoder": str(enc),
        "decoder": str(dec),
        "joiner": str(joi),
        "tokens": str(tok),
        "files": files_meta,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Setup DeepPilot local sherpa-onnx ASR manifest")
    ap.add_argument("--dir", default=str(ROOT / ".cache/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"))
    ap.add_argument("--out", default=str(ROOT / ".cache/models/asr_models_local.json"))
    args = ap.parse_args()

    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from freefall.fastlane.asr_local import verify_manifest

    out = build_manifest(Path(args.dir), Path(args.out))
    verify_manifest(out)
    print(f"[OK] ASR manifest generated & SHA256 verified: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
