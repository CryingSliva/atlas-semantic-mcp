"""真实模型提供方抽象层（严禁内置伪造高分的假模型）。

支持两种真实执行通道：
1. OpenAICompatibleProvider：读取 .env / 环境变量，调用 OpenAI 兼容 API（如 DeepSeek、Qwen、OpenAI）。
2. CodexCLIProvider：在完全隔离的空临时目录下调用本机 `codex exec`，强制 JSON Schema 输出并提取真实 Token。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

DECISION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["SQL", "REFUSE"]},
        "sql": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "sql", "reason"],
    "additionalProperties": False,
}


@dataclass
class LLMResponse:
    text: str
    latency_ms: int
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    provider_name: str = ""
    model_name: str = ""


def _load_dotenv(env_path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


class LLMProvider:
    provider_label: str = "unknown"
    model_label: str = "unknown"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        raise NotImplementedError


class OpenAICompatibleProvider(LLMProvider):
    """通过 OpenAI 兼容接口调用真实大模型。"""

    def __init__(self, env_path: Path | None = None) -> None:
        dotenv = _load_dotenv(env_path or Path(".env"))
        self.api_key = os.environ.get("LLM_API_KEY") or dotenv.get("LLM_API_KEY") or ""
        self.base_url = os.environ.get("LLM_BASE_URL") or dotenv.get("LLM_BASE_URL") or "https://api.openai.com/v1"
        self.model = os.environ.get("LLM_MODEL") or dotenv.get("LLM_MODEL") or "gpt-4o-mini"
        self.timeout = float(os.environ.get("LLM_TIMEOUT_SECONDS") or dotenv.get("LLM_TIMEOUT_SECONDS") or 60)
        self.provider_label = "openai-compatible"
        self.model_label = self.model
        if not self.api_key:
            raise RuntimeError(
                "未检测到 LLM_API_KEY。请复制 .env.example 为 .env 并填入真实 API Key，"
                "或改用 --provider codex 调用本机 codex CLI。"
            )
        from openai import OpenAI

        self._client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.timeout)

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        t0 = time.perf_counter()
        resp = self._client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        content = resp.choices[0].message.content or ""
        usage = resp.usage
        return LLMResponse(
            text=content,
            latency_ms=latency_ms,
            prompt_tokens=getattr(usage, "prompt_tokens", None) if usage else None,
            completion_tokens=getattr(usage, "completion_tokens", None) if usage else None,
            provider_name=self.provider_label,
            model_name=self.model,
        )


def _extract_codex_telemetry(jsonl_stdout: str) -> tuple[Optional[int], Optional[int], str]:
    """从 codex exec --json 事件流中提取真实 Token 与模型名（若存在）。"""
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    model_name = ""

    def _walk_usage(obj: Any) -> None:
        nonlocal prompt_tokens, completion_tokens, model_name
        if isinstance(obj, dict):
            if not model_name and isinstance(obj.get("model"), str) and obj["model"].strip():
                model_name = obj["model"].strip()
            usage = obj.get("usage")
            if isinstance(usage, dict):
                inp = usage.get("input_tokens")
                out = usage.get("output_tokens")
                if isinstance(inp, int):
                    prompt_tokens = (prompt_tokens or 0) + inp
                if isinstance(out, int):
                    completion_tokens = (completion_tokens or 0) + out
            for val in obj.values():
                if isinstance(val, (dict, list)):
                    _walk_usage(val)
        elif isinstance(obj, list):
            for item in obj:
                _walk_usage(item)

    for raw_line in (jsonl_stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        _walk_usage(evt)

    return prompt_tokens, completion_tokens, model_name


class CodexCLIProvider(LLMProvider):
    """在空临时工作区中隔离调用本机 codex exec（防读盘作弊 + 强制 JSON Schema 输出）。"""

    def __init__(self, timeout_seconds: int = 120) -> None:
        exe = shutil.which("codex")
        if not exe:
            fallback = Path(r"C:\Users\Administrator\AppData\Local\Programs\OpenAI\Codex\bin\codex.exe")
            if fallback.exists():
                exe = str(fallback)
        if not exe:
            raise RuntimeError("未找到本机 codex CLI，请安装或在 PATH 中配置 codex。")
        self.exe = exe
        self.timeout_seconds = timeout_seconds
        self.provider_label = "codex-cli"
        self.model_label = "codex-default (effort=low)"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        merged = (
            "[Isolation Instruction]\n"
            "严禁执行任何 shell 命令、工具调用或读取任何本地文件；仅基于下方提供的文本直接输出符合 JSON Schema 的 JSON 对象。\n\n"
            f"[System]\n{system_prompt}\n\n"
            f"[User]\n{user_prompt}"
        )

        with tempfile.TemporaryDirectory(prefix="atlas_codex_eval_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            empty_cwd = tmp_root / "empty_ws"
            empty_cwd.mkdir(parents=True, exist_ok=True)
            schema_path = tmp_root / "decision_schema.json"
            last_msg_path = tmp_root / "last_message.txt"
            schema_path.write_text(json.dumps(DECISION_JSON_SCHEMA, ensure_ascii=False), encoding="utf-8")

            cmd = [
                self.exe,
                "exec",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ignore-rules",
                "-C",
                str(empty_cwd),
                "-c",
                'model_reasoning_effort="low"',
                "--json",
                "-o",
                str(last_msg_path),
                "--output-schema",
                str(schema_path),
                "-",
            ]
            t0 = time.perf_counter()
            proc = subprocess.run(
                cmd,
                input=merged,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=self.timeout_seconds,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:500]
                raise RuntimeError(f"codex exec 调用失败 (exit={proc.returncode}): {detail}")

            prompt_tokens, completion_tokens, detected_model = _extract_codex_telemetry(proc.stdout)
            if last_msg_path.exists():
                output_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
            else:
                output_text = proc.stdout.strip()

            final_model = detected_model or self.model_label
            if detected_model:
                self.model_label = detected_model

            return LLMResponse(
                text=output_text,
                latency_ms=latency_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                provider_name=self.provider_label,
                model_name=final_model,
            )


def build_provider(name: str, env_path: Path | None = None) -> LLMProvider:
    lowered = name.strip().lower()
    if lowered == "openai":
        return OpenAICompatibleProvider(env_path=env_path)
    if lowered == "codex":
        return CodexCLIProvider()
    raise ValueError(f"不支持的 provider: {name}（仅支持 openai 或 codex）")
