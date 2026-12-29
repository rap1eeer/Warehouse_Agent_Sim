"""OpenAI 兼容的大模型客户端（零依赖，只用标准库）。

设计要点：
  · **provider 无关**：改 base_url + model 就能换任何兼容端点
  · **结构化输出**：json_chat() 负责剥代码块、抓 JSON、解析失败自动重问一次
  · **重试**：只对 429 / 5xx / 超时重试，指数退避；4xx 参数错误不重试（重试也没用）
  · **缓存**：消息指纹相同直接返回，agent 里同一状态被反复问不会重复计费
  · **可观测**：调用次数、token、缓存命中、失败、延迟全部记账，面板上能看

这里是唯一联网的地方。上层（advisor）只调 chat / json_chat，不碰 HTTP。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from collections import deque
from typing import Any, Dict, List, Optional

from .config import llm_config


@dataclass
class LLMStats:
    attempts: int = 0         # 实际HTTP尝试，含失败/重试；缓存命中不计入
    calls: int = 0            # 成功的响应次数；含失败的尝试总数见attempts
    cache_hits: int = 0
    failures: int = 0
    scoreboard: int = 0       # 请求次数（含缓存）
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency: float = 0.0
    last_error: str = ""
    last_model: str = ""

    def as_dict(self) -> dict:
        d = asdict(self)
        d["avg_latency"] = round(self.latency / self.calls, 3) if self.calls else 0.0
        d["total_tokens"] = self.prompt_tokens + self.completion_tokens
        d["latency"] = round(self.latency, 2)
        return d


class LLMError(RuntimeError):
    pass


def _extract_json(text: str) -> Optional[dict]:
    """从模型输出里抓出第一个合法 JSON 对象。

    模型常见的三种脏输出：整段包 ```json 代码块、前后带解说、直接裸 JSON。
    这里统一处理，并且用括号配对而不是贪婪正则 —— 嵌套对象用贪婪正则会截错。
    """
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        break
                    return obj if isinstance(obj, dict) else None
        start = text.find("{", start + 1)
    return None


class LLMClient:
    RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504}

    def __init__(
        self,
        base: Optional[str] = None,
        key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: int = 2,
        cache_size: int = 512,
    ):
        cfg = llm_config()
        self.base = (base or cfg["base"]).rstrip("/")
        self.api_key = key if key is not None else cfg["key"]
        self.model = model or cfg["model"]
        self.timeout = timeout if timeout is not None else cfg["timeout"]
        self.retries = retries
        self.cache_size = cache_size
        self.stats = LLMStats(last_model=self.model)
        self._cache: Dict[str, str] = {}
        self._order: List[str] = []
        self._lock = threading.Lock()
        self.request_log = deque(maxlen=200)

    def before_request(self, tag: str) -> None:
        """实验可覆盖此钩子限制真实HTTP次数；正常运行不设额外限制。"""

    # ------------------------------------------------------------------ 元信息

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def info(self) -> dict:
        return {
            "model": self.model,
            "base": self.base,
            "enabled": self.enabled,
            "stats": self.stats.as_dict(),
        }

    # ------------------------------------------------------------------ 主入口

    def chat(
        self,
        messages: List[dict],
        temperature: float = 0.0,
        max_tokens: int = 512,
        use_cache: bool = True,
        tag: str = "",
    ) -> str:
        if not self.enabled:
            raise LLMError("未配置 API Key")

        key = self._fingerprint(messages, temperature, max_tokens)
        with self._lock:
            self.stats.scoreboard += 1
            if use_cache and key in self._cache:
                self.stats.cache_hits += 1
                return self._cache[key]

        payload = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": messages,
            "stream": False,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        last_err = ""
        for attempt in range(self.retries + 1):
            try:
                self.before_request(tag)
            except LLMError as e:
                with self._lock:
                    self.stats.failures += 1
                    self.stats.last_error = str(e)
                raise
            t0 = time.monotonic()
            with self._lock:
                self.stats.attempts += 1
            trace = {"tag": tag, "attempt": attempt + 1, "requested_model": self.model,
                     "messages": messages, "max_tokens": max_tokens}
            try:
                req = urllib.request.Request(
                    f"{self.base}/chat/completions", data=body, headers=headers, method="POST"
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                dt = time.monotonic() - t0

                content = data["choices"][0]["message"]["content"] or ""
                usage = data.get("usage") or {}
                with self._lock:
                    self.stats.calls += 1
                    self.stats.latency += dt
                    self.stats.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                    self.stats.completion_tokens += int(usage.get("completion_tokens") or 0)
                    self.stats.last_model = str(data.get("model") or self.model)
                    if use_cache:
                        self._remember(key, content)
                    trace.update(ok=True, returned_model=self.stats.last_model, response=content,
                                 usage=dict(usage), latency_s=round(dt, 4))
                    self.request_log.append(trace)
                return content

            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}: {e.reason}"
                retryable = e.code in self.RETRYABLE
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = f"网络错误: {e}"
                retryable = True
            except (KeyError, IndexError, json.JSONDecodeError) as e:
                last_err = f"响应格式异常: {e}"
                retryable = False

            with self._lock:
                trace.update(ok=False, error=last_err, latency_s=round(time.monotonic()-t0, 4))
                self.request_log.append(trace)

            if not retryable or attempt >= self.retries:
                break
            time.sleep(0.6 * (2**attempt))

        with self._lock:
            self.stats.failures += 1
            self.stats.last_error = last_err
        raise LLMError(f"[{tag or 'chat'}] {last_err}")

    def json_chat(
        self,
        messages: List[dict],
        temperature: float = 0.0,
        max_tokens: int = 512,
        use_cache: bool = True,
        tag: str = "",
    ) -> Optional[dict]:
        """要 JSON 的调用。解析不出来就带着纠错提示重问一次。"""
        try:
            raw = self.chat(messages, temperature, max_tokens, use_cache, tag)
        except LLMError:
            return None

        obj = _extract_json(raw)
        if obj is not None:
            return obj

        # 第二次：把上次的脏输出原样贴回去，要求只输出 JSON
        retry_msgs = messages + [
            {"role": "assistant", "content": raw[:600]},
            {"role": "user", "content": "上面的输出不是合法 JSON。只输出一个 JSON 对象，不要任何其他字符。"},
        ]
        try:
            raw2 = self.chat(retry_msgs, temperature, max_tokens, use_cache=False, tag=tag + "/retry")
        except LLMError:
            return None
        return _extract_json(raw2)

    # ------------------------------------------------------------------ 内部

    def _fingerprint(self, messages: List[dict], temperature: float, max_tokens: int) -> str:
        blob = json.dumps(
            {"m": messages, "t": temperature, "n": max_tokens, "model": self.model},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha1(blob.encode("utf-8")).hexdigest()

    def _remember(self, key: str, content: str) -> None:
        if key in self._cache:
            return
        self._cache[key] = content
        self._order.append(key)
        while len(self._order) > self.cache_size:
            self._cache.pop(self._order.pop(0), None)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._order.clear()
