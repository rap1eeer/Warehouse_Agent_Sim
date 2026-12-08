"""启动期配置：从 .env / 环境变量里读大模型端点。

优先级：真实环境变量 > 项目根目录 .env > 内置默认值。
.env 只存本地密钥，不进版本库（见 .gitignore）。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"


def load_env(path: Path = ENV_FILE) -> dict:
    """把 .env 里的键值塞进 os.environ（已存在的不覆盖）。"""
    loaded: dict = {}
    if not path.is_file():
        return loaded
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip("'\"")
        if not key:
            continue
        loaded[key] = val
        os.environ.setdefault(key, val)
    return loaded


def llm_config() -> dict:
    return {
        "base": (os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com/v1").rstrip("/"),
        "key": os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "",
        "model": os.environ.get("LLM_MODEL") or "deepseek-chat",
        "timeout": float(os.environ.get("LLM_TIMEOUT") or 20.0),
    }
