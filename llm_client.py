import json
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Tuple

import requests

from ai_config import (
    CLOUD_FALLBACK_ORDER,
    DEFAULT_CLOUD_MODELS,
    GROQ_BASE_URL,
    GROQ_MODELS,
    GROQ_API_KEYS,
    OLLAMA_HOST,
    OLLAMA_MODEL,
    OPENROUTER_BASE_URL,
    OPENROUTER_MODELS,
    OPENROUTER_API_KEYS,
    OPENROUTER_BASE_URLS,
    MISTRAL_MODELS,
    MISTRAL_API_KEYS,
    POLLINATIONS_BASE_URL,
    POLLINATIONS_MODELS,
    _parse_env_list,
    REQUEST_TIMEOUT_SECONDS,
    LLM_MAX_RETRIES,
    LLM_RETRY_BACKOFF_SECONDS,
    MAX_COMPLETION_TOKENS,
    get_reports_dir,
)


class RateLimitError(RuntimeError):
    pass


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"").strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _get_vram_usage() -> Tuple[Optional[int], Optional[int]]:
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if result.returncode != 0:
            return None, None
        line = result.stdout.strip().splitlines()[0]
        used_str, total_str = [part.strip() for part in line.split(",")]
        return int(used_str), int(total_str)
    except Exception:
        return None, None


class HybridLLMClient:
    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        repo_root = Path(__file__).resolve().parent
        _load_dotenv(repo_root / ".env")
        self.ollama_available = self._check_ollama_ready()
        self.last_provider: Optional[str] = None
        self.last_model: Optional[str] = None

    def _check_ollama_ready(self) -> bool:
        try:
            response = requests.get(
                f"{OLLAMA_HOST}/api/tags", timeout=5
            )
            if response.status_code != 200:
                self.logger.warning("Ollama not ready: status=%s", response.status_code)
                return False
            payload = response.json()
            models = {m.get("name") for m in payload.get("models", [])}
            if OLLAMA_MODEL not in models:
                self.logger.warning(
                    "Ollama model not found locally: %s. Available: %s",
                    OLLAMA_MODEL,
                    sorted(models),
                )
                return False
            return True
        except Exception as exc:
            self.logger.warning("Ollama check failed: %s", exc)
            return False

    def _log_inference(
        self,
        provider: str,
        model: str,
        backend: str,
        duration_s: float,
    ) -> None:
        used, total = _get_vram_usage()
        vram = "unknown"
        device = "cpu/unknown"
        if used is not None and total is not None:
            vram = f"{used}/{total}MB"
            device = "gpu"
        self.logger.info(
            "inference provider=%s model=%s backend=%s device=%s duration_s=%.2f vram=%s",
            provider,
            model,
            backend,
            device,
            duration_s,
            vram,
        )

    def _save_run_record(self, record: Dict[str, object]) -> None:
        reports_dir = get_reports_dir()
        reports_dir.mkdir(parents=True, exist_ok=True)
        path = reports_dir / "analysis_runs.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=True) + "\n")

    def _ollama_chat(self, system_prompt: str, user_prompt: str) -> str:
        start = time.time()
        payload = {
            "model": OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "options": {
                "num_predict": MAX_COMPLETION_TOKENS,
                "temperature": 0.2,
            },
        }
        response = requests.post(
            f"{OLLAMA_HOST}/api/chat",
            json=payload,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
        content = data.get("message", {}).get("content", "")
        duration = time.time() - start
        self._log_inference("local", OLLAMA_MODEL, "ollama", duration)
        self.last_provider = "local"
        self.last_model = OLLAMA_MODEL
        self._save_run_record(
            {
                "run_id": uuid.uuid4().hex,
                "provider": "local",
                "model": OLLAMA_MODEL,
                "backend": "ollama",
                "duration_ms": int(duration * 1000),
                "success": True,
            }
        )
        return content

    def _cloud_chat(
        self,
        provider: str,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        max_retries: Optional[int] = None,
    ) -> str:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": MAX_COMPLETION_TOKENS,
        }
        last_error: Optional[Exception] = None
        retries = max_retries or LLM_MAX_RETRIES
        for attempt in range(1, retries + 1):
            start = time.time()
            response = requests.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else LLM_RETRY_BACKOFF_SECONDS * attempt
                except ValueError:
                    delay = LLM_RETRY_BACKOFF_SECONDS * attempt
                if attempt >= retries:
                    raise RateLimitError(f"{provider} rate limited")
                self.logger.warning(
                    "Rate limited by %s (attempt %s/%s). Sleeping %.1fs",
                    provider,
                    attempt,
                    retries,
                    delay,
                )
                time.sleep(delay)
                continue
            try:
                response.raise_for_status()
                data = response.json()
                break
            except Exception as exc:
                last_error = exc
                if attempt < retries:
                    delay = LLM_RETRY_BACKOFF_SECONDS * attempt
                    self.logger.warning(
                        "LLM request failed (%s, attempt %s/%s). Sleeping %.1fs",
                        provider,
                        attempt,
                        retries,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise
        else:
            if last_error:
                raise last_error
            raise RuntimeError("LLM request failed after retries.")

        content = data["choices"][0]["message"]["content"]
        duration = time.time() - start
        self._log_inference(provider, model, "cloud", duration)
        self.last_provider = provider
        self.last_model = model
        self._save_run_record(
            {
                "run_id": uuid.uuid4().hex,
                "provider": provider,
                "model": model,
                "backend": "cloud",
                "duration_ms": int(duration * 1000),
                "success": True,
            }
        )
        return content

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        if self.ollama_available:
            try:
                return self._ollama_chat(system_prompt, user_prompt)
            except Exception as exc:
                self.logger.warning("Local model failed, switching to cloud: %s", exc)

        for provider in CLOUD_FALLBACK_ORDER:
            if provider == "GROQ":
                keys = _parse_env_list("GROQ_API_KEYS", os.getenv("GROQ_API_KEY", ""))
                models = _parse_env_list("GROQ_MODELS", ",".join(GROQ_MODELS))
                if not keys:
                    self.logger.warning("GROQ_API_KEYS/GROQ_API_KEY missing; skipping")
                    continue
                for key_index, key in enumerate(keys, start=1):
                    for model_name in models:
                        try:
                            return self._cloud_chat(
                                "groq",
                                GROQ_BASE_URL,
                                key,
                                model_name,
                                system_prompt,
                                user_prompt,
                                max_retries=1,
                            )
                        except RateLimitError:
                            self.logger.warning(
                                "Groq rate limit (key #%s, model=%s). Trying next.",
                                key_index,
                                model_name,
                            )
                            continue
                        except Exception as exc:
                            self.logger.warning(
                                "Groq failed (key #%s, model=%s): %s",
                                key_index,
                                model_name,
                                exc,
                            )
                            continue

            if provider == "OPENROUTER":
                keys = _parse_env_list("OPENROUTER_API_KEYS", os.getenv("OPENROUTER_API_KEY", ""))
                models = _parse_env_list("OPENROUTER_MODELS", ",".join(OPENROUTER_MODELS))
                base_urls = _parse_env_list("OPENROUTER_BASE_URLS", OPENROUTER_BASE_URL)
                if not keys:
                    self.logger.warning("OPENROUTER_API_KEYS/OPENROUTER_API_KEY missing; skipping")
                    continue
                if not models:
                    models = [DEFAULT_CLOUD_MODELS.get("OPENROUTER", "openrouter/free")]
                if not base_urls:
                    base_urls = [OPENROUTER_BASE_URL]
                for base_url in base_urls:
                    for key_index, key in enumerate(keys, start=1):
                        consecutive_429 = 0
                        for model_name in models:
                            try:
                                return self._cloud_chat(
                                    "openrouter",
                                    base_url,
                                    key,
                                    model_name,
                                    system_prompt,
                                    user_prompt,
                                    max_retries=1,
                                )
                            except RateLimitError:
                                consecutive_429 += 1
                                self.logger.warning(
                                    "OpenRouter rate limit (key #%s, model=%s, base=%s). Trying next.",
                                    key_index,
                                    model_name,
                                    base_url,
                                )
                                if consecutive_429 >= 2:
                                    self.logger.warning(
                                        "OpenRouter key #%s hit %s consecutive 429s; rotating to next key/provider.",
                                        key_index,
                                        consecutive_429,
                                    )
                                    break
                                continue
                            except Exception as exc:
                                consecutive_429 = 0
                                self.logger.warning(
                                    "OpenRouter failed (key #%s, model=%s, base=%s): %s",
                                    key_index,
                                    model_name,
                                    base_url,
                                    exc,
                                )
                                continue

            if provider == "MISTRAL":
                keys = _parse_env_list("MISTRAL_API_KEYS", os.getenv("MISTRAL_API_KEY", ""))
                models = _parse_env_list("MISTRAL_MODELS", ",".join(MISTRAL_MODELS))
                if not keys:
                    self.logger.warning("MISTRAL_API_KEYS/MISTRAL_API_KEY missing; skipping")
                    continue
                for key_index, key in enumerate(keys, start=1):
                    for model_name in models:
                        try:
                            return self._cloud_chat(
                                "mistral",
                                "https://api.mistral.ai/v1",
                                key,
                                model_name,
                                system_prompt,
                                user_prompt,
                                max_retries=1,
                            )
                        except RateLimitError:
                            self.logger.warning("Mistral rate limit (model=%s). Trying next.", model_name)
                            continue
                        except Exception as exc:
                            self.logger.warning("Mistral failed (model=%s): %s", model_name, exc)
                            continue

            if provider == "POLLINATIONS":
                for model_name in POLLINATIONS_MODELS:
                    try:
                        return self._cloud_chat(
                            "pollinations",
                            POLLINATIONS_BASE_URL,
                            "dummy-no-key",
                            model_name,
                            system_prompt,
                            user_prompt,
                            max_retries=1,
                        )
                    except Exception as exc:
                        self.logger.warning("Pollinations failed (model=%s): %s", model_name, exc)
                        continue

            if provider == "DEEPSEEK":
                key = os.getenv("DEEPSEEK_API_KEY", "")
                if not key:
                    continue
                try:
                    return self._cloud_chat(
                        "deepseek",
                        "https://api.deepseek.com/v1",
                        key,
                        DEFAULT_CLOUD_MODELS.get("DEEPSEEK", "deepseek-chat"),
                        system_prompt,
                        user_prompt,
                    )
                except Exception as exc:
                    self.logger.warning("DeepSeek failed: %s", exc)
                    continue

            if provider == "OPENAI":
                key = os.getenv("OPENAI_API_KEY", "")
                if not key:
                    continue
                try:
                    return self._cloud_chat(
                        "openai",
                        "https://api.openai.com/v1",
                        key,
                        DEFAULT_CLOUD_MODELS.get("OPENAI", "gpt-4o-mini"),
                        system_prompt,
                        user_prompt,
                    )
                except Exception as exc:
                    self.logger.warning("OpenAI failed: %s", exc)
                    continue

        raise RuntimeError("No available LLM backend. All local and cloud providers in fallback chain exhausted.")
