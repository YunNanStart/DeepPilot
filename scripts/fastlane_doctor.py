# -*- coding: utf-8 -*-
"""FastLane preflight doctor: checks environment, local model endpoint/key, ASR model SHA256, binaries and desktop.

Never prints API keys. Exit code 0 = ready; non-zero = unmet checks (reported clearly in Chinese).
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import ctypes


def check(name: str, ok: bool, detail: str = "") -> bool:
    tag = "OK  " if ok else "FAIL"
    print(f"[{tag}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    results = []
    results.append(check("Python 版本 >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0]))

    # sherpa_onnx + model manifest SHA256
    try:
        import sherpa_onnx  # noqa: F401

        results.append(check("sherpa-onnx 本地语音识别库可导入", True, getattr(sherpa_onnx, "__version__", "installed")))
    except Exception as e:
        results.append(check("sherpa-onnx 本地语音识别库可导入", False, str(e)))

    try:
        from freefall.fastlane.config import FastLaneConfig
        from freefall.fastlane.asr_local import verify_manifest

        cfg = FastLaneConfig()
        man = cfg.resolve_manifest_path()
        data = verify_manifest(man)
        results.append(check("本地流式 ASR INT8 模型文件与 SHA256 校验", True, str(man)))

        try:
            key = cfg.model_api_key()
            results.append(check("本地模型 API Key 可解析（不回显密钥）", bool(key), f"长度 {len(key)}"))
        except Exception as e:
            key = None
            results.append(check("本地模型 API Key 可解析", False, str(e)))

        try:
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            req = urllib.request.Request(cfg.planner_base_url.rstrip("/") + "/models", headers=headers)
            with urllib.request.urlopen(req, timeout=4) as r:
                models = json.loads(r.read().decode("utf-8")).get("data", [])
                ids = {m.get("id") for m in models}
                ok = r.status == 200 and cfg.planner_model_primary in ids and cfg.planner_model_secondary in ids
                results.append(check(
                    f"本地模型服务 {cfg.planner_base_url} 可达且两个 Flash 模型可用",
                    ok,
                    f"主={cfg.planner_model_primary} 备={cfg.planner_model_secondary} 共{len(models)}个模型",
                ))
        except Exception as e:
            results.append(check(f"本地模型服务 {cfg.planner_base_url} 可达", False, f"{type(e).__name__}: {e}"))
    except Exception as e:
        results.append(check("FastLane 配置/模型清单检查", False, str(e)))

    # Binaries
    target_dir = Path(r"D:\ft-target\release")
    for b in ("freefall-winlive.exe", "winlive-fixture.exe"):
        cand = target_dir / b
        if not cand.exists():
            cand = ROOT / "target" / "release" / b
        results.append(check(f"原生客户端二进制 {b} 存在", cand.exists(), str(cand)))

    # Desktop interactive (only Windows)
    try:
        u32 = ctypes.windll.user32
        u32.OpenInputDesktop.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        u32.OpenInputDesktop.restype = ctypes.c_void_p
        h = u32.OpenInputDesktop(0, False, 0x0100)
        if h:
            u32.CloseDesktop(ctypes.c_void_p(h))
        results.append(check("Windows 输入桌面处于未锁屏可交互状态", bool(h)))
    except Exception as e:
        results.append(check("Windows 输入桌面检测", False, str(e)))

    ok = all(results)
    print(f"\nDOCTOR_SUMMARY {'PASS' if ok else 'FAIL'} ({sum(results)}/{len(results)})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
