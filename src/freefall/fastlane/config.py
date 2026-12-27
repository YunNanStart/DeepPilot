"""FastLane configuration and safe local credential resolution (never logs secrets)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


class MissingPlannerKey(RuntimeError):
    """No planner API key found in explicit config, environment or local proxy settings."""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


@dataclass
class FastLaneConfig:
    # OpenAI-compatible Chat Completions endpoint (local wb_proxy by default; never GPT).
    planner_base_url: str = "http://127.0.0.1:18888/v1"
    planner_api_key: str | None = field(default=None, repr=False)
    planner_api_key_env: str = "FASTLANE_MODEL_API_KEY"
    wb_proxy_settings_path: str = r"D:\Tools\workbuddy2api-hub\accounts-readonly\settings.json"

    # Measured-capable Flash models on local-relay (both verified to accept image input).
    planner_model_primary: str = "kimi-k3.2-flash"
    planner_effort_primary: str = "low"
    planner_model_secondary: str = "deepseek-v4.1-flash"
    planner_effort_secondary: str = "none"
    planner_strategy: str = "race"  # "race" | "single" | "hedge" (live voice runtime defaults FASTLANE_STRATEGY to "single")
    planner_hedge_after_ms: int = 800
    planner_first_line_timeout_s: float = 9.0
    planner_request_timeout_s: float = 20.0
    planner_max_tokens: int = 256
    planner_temperature: float = 0.0
    planner_keepalive_s: float = 45.0

    # Execution & safety budgets
    max_concurrent_vlm: int = 6
    max_batch_steps: int = 8
    max_type_chunk: int = 100
    max_active_tasks: int = 8
    task_credit_limit: float = 20.0
    session_credit_limit: float = 200.0

    # Speculative voice planning during partial speech
    speculative_enabled: bool = True
    speculative_quiet_ms: int = 220
    speculative_cooldown_ms: int = 900

    # Local ASR (sherpa-onnx INT8 streaming)
    asr_model_manifest: str = ""
    asr_num_threads: int = 2
    asr_silence_s: float = 0.38
    asr_enabled: bool = True
    voice_reply: bool = False  # local SAPI TTS optional (off by default -> text cards, zero speaker self-loop)

    # Task bounds
    max_task_turns: int = 12
    max_task_seconds: float = 180.0
    drive_allowed: bool = True  # standalone FastLane brain allows Drive when client's own ceiling permits

    def __post_init__(self) -> None:
        if self.planner_strategy not in ("race", "single", "hedge"):
            raise ValueError(f"planner_strategy must be race/single/hedge, got {self.planner_strategy!r}")
        if not (1 <= self.max_concurrent_vlm <= 32):
            raise ValueError("max_concurrent_vlm out of range 1..32")
        if not (1 <= self.max_batch_steps <= 16):
            raise ValueError("max_batch_steps out of range 1..16")
        if not (1 <= self.max_type_chunk <= 100):
            raise ValueError("max_type_chunk must be in 1..100")
        if self.planner_max_tokens < 32:
            raise ValueError("planner_max_tokens too small")
        if self.planner_request_timeout_s <= 0 or self.planner_first_line_timeout_s <= 0:
            raise ValueError("planner timeouts must be positive")
        if not (0.1 <= self.asr_silence_s <= 3.0):
            raise ValueError("asr_silence_s out of range")

    def resolve_manifest_path(self) -> Path:
        if self.asr_model_manifest:
            return Path(self.asr_model_manifest)
        cand = repo_root() / ".cache" / "models" / "asr_models_local.json"
        if cand.exists():
            return cand
        cwd_cand = Path.cwd() / ".cache" / "models" / "asr_models_local.json"
        return cwd_cand if cwd_cand.exists() else cand

    def model_api_key(self) -> str:
        """Resolve key: explicit -> env/.env -> local wb_proxy settings file. Never prints it."""
        if self.planner_api_key:
            return self.planner_api_key.strip()
        try:
            from dotenv import load_dotenv  # python-dotenv is pinned upstream

            load_dotenv(override=False)
        except Exception:
            pass
        env_val = os.environ.get(self.planner_api_key_env, "").strip()
        if env_val:
            return env_val
        p = Path(self.wb_proxy_settings_path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise MissingPlannerKey(
                f"cannot read local model credentials from {p} (set {self.planner_api_key_env})"
            ) from exc
        keys = data.get("api_keys")
        found = _extract_key_from_api_keys(keys)
        if found:
            return found
        raise MissingPlannerKey(f"no api_keys entry with a key field in {p} (set {self.planner_api_key_env})")


def _extract_key_from_api_keys(keys) -> str | None:
    if isinstance(keys, list):
        for item in keys:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict):
                # Prefer explicit "key" field (not "id" UUID)
                v = item.get("key") or item.get("api_key")
                if isinstance(v, str) and v.strip():
                    return v.strip()
    elif isinstance(keys, dict):
        v = keys.get("key")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None
