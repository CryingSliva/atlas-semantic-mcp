"""真实模型提供方抽象层（严禁内置伪造高分的假模型）。

支持两种真实执行通道：
1. OpenAICompatibleProvider：读取 .env / 环境变量，调用 OpenAI 兼容 API（如 DeepSeek、Qwen、OpenAI）。
2. CodexCLIProvider：调用本机 `codex exec --ephemeral --sandbox read-only` 执行只读推理。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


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
            provider_name="openai-compatible",
            model_name=self.model,
        )


class CodexCLIProvider(LLMProvider):
    """通过本机 codex exec --ephemeral --sandbox read-only 调用真实模型。"""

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

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        merged = f"[System]\n{system_prompt}\n\n[User]\n{user_prompt}"
        t0 = time.perf_counter()
        proc = subprocess.run(
            [self.exe, "exec", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "-"],
            input=merged,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=self.timeout_seconds,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        if proc.returncode != 0:
            raise RuntimeError(f"codex exec 调用失败 (exit={proc.returncode}): {proc.stderr.strip()[:400]}")
        return LLMResponse(
            text=proc.stdout.strip(),
            latency_ms=latency_ms,
            provider_name="codex-cli",
            model_name="codex-default",
        )


def build_provider(name: str, env_path: Path | None = None) -> LLMProvider:
    lowered = name.strip().lower()
    if lowered == "openai":
        return OpenAICompatibleProvider(env_path=env_path)
    if lowered == "codex":
        return CodexCLIProvider()
    raise ValueError(f"不支持的 provider: {name}（仅支持 openai 或 codex）")
