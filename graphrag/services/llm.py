from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import replace
import asyncio
import hashlib
import json
import logging
import math
import os
import re
from time import perf_counter
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import psycopg
from services.postgres_store import PostgresStore
from services.model_config import ModelConfigService, ModelRuntimeConfig
from services.prompt_service import PromptNotFoundError, PromptService, PromptServiceUnavailableError
from services.education_history_recovery import recover_education_history_from_text
from services.work_history_recovery import recover_work_history_from_text

from models import (
    CandidateProfileExtraction,
    EducationHistoryExtraction,
    JobSkillExtraction,
    JobProfileExtraction,
    LLMRerankResponse,
    WorkHistoryExtraction,
)


logger = logging.getLogger(__name__)


def _openai_api_base_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    return normalized if normalized.endswith("/v1") else f"{normalized}/v1"


def _normalize_job_skill_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []

    normalized: list[dict[str, Any]] = []
    skill_indexes: dict[str, int] = {}
    for item in value:
        if isinstance(item, str):
            skill = {'name': item}
        elif isinstance(item, dict):
            skill = item
        else:
            continue

        name = skill.get('name') or skill.get('skill') or skill.get('text')
        if not isinstance(name, str) or not name.strip():
            continue
        name = re.sub(r'\s+', ' ', name).strip()

        raw_priority = str(skill.get('priority') or skill.get('importance') or '').strip().lower()
        normalized_priority = re.sub(r'[^a-z0-9]+', '_', raw_priority).strip('_')
        priority = 'NiceToHave' if any(token in normalized_priority for token in ('nice', 'optional', 'preferred', 'desirable')) else 'Mandatory'

        raw_category = str(skill.get('category') or '').strip().lower()
        normalized_category = re.sub(r'[^a-z]+', '', raw_category)
        category = 'SoftSkill' if normalized_category in {'soft', 'softskill'} else 'HardSkill' if normalized_category in {'hard', 'hardskill'} else None

        key = name.casefold()
        if key in skill_indexes:
            existing = normalized[skill_indexes[key]]
            if priority == 'Mandatory':
                existing['priority'] = 'Mandatory'
            if existing.get('category') is None and category is not None:
                existing['category'] = category
            continue

        skill_data: dict[str, Any] = {'name': name, 'priority': priority}
        if category is not None:
            skill_data['category'] = category
        skill_indexes[key] = len(normalized)
        normalized.append(skill_data)

    return normalized


def _configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    if not root_logger.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )


_configure_logging()

_CURRENT_DATE_TOKENS = {"heute", "present", "today", "now", "aktuell", "current"}
_DATE_RANGE_PATTERN = re.compile(r"(\d{4})\s*[\u2013\u2014-]\s*(heute|present|today|now|aktuell|current|\d{4})", re.IGNORECASE)


_ROLE_TITLE_WORDS = (
    # Englisch
    "developer", "engineer", "manager", "consultant", "analyst", "architect",
    "specialist", "administrator", "designer", "scientist", "officer",
    "director", "trainee", "intern", "freelancer",
    # Deutsch
    "entwickler", "berater", "beraterin", "ingenieur", "ingenieurin",
    "sachbearbeiter", "sachbearbeiterin", "fachinformatiker", "werkstudent",
    "praktikant", "praktikantin", "geschaeftsfuehrer", "projektleiter",
    "teamleiter", "mitarbeiter", "mitarbeiterin",
    # Senioritaet
    "senior", "junior", "principal", "praktikum",
)

_ROLE_TITLE_PATTERN = re.compile(
    r"\b(?:" + "|".join(_ROLE_TITLE_WORDS) + r")\b", re.IGNORECASE
)


class LLMService:
    RERANK_OUTPUT_TOKEN_LIMIT = 4096
    JOB_PROFILE_OUTPUT_TOKEN_LIMIT = 8192
    JOB_PROFILE_LIGHTWEIGHT_OUTPUT_TOKEN_LIMIT = 4096

    RERANK_INSTRUCTION = (
        "Bewerte die Kandidatinnen und Kandidaten relativ zueinander und erkläre die Rangfolge nachvollziehbar. "
        "Die Antwort muss für jedes Objekt candidate_id, score, explanation, strengths und weaknesses enthalten. "
        "strengths und weaknesses müssen jeweils Arrays mit 3 bis 5 prägnanten, aber inhaltlich konkreten Punkten sein. "
        "Jeder Punkt soll eine echte fachliche oder fachnahe Aussage enthalten, keine generischen Floskeln. "
        "Nenne pro Punkt nach Möglichkeit konkrete Skills, Erfahrungsaspekte, Rollenbezüge, Standort- oder Sprach-Aspekte. "
        "Die explanation muss 2 bis 4 Sätze lang sein, das Gesamturteil enthalten und auf die wichtigsten Abwägungen eingehen. "
        "Vermeide Wiederholungen zwischen strengths, weaknesses und explanation. "
        "Wenn etwas nicht belegt ist, schreibe das explizit als Unsicherheit statt es zu erfinden."
    )

    def __init__(
        self,
        base_url: str,
        chat_model: str,
        embedding_model: str,
        embedding_dimensions: int,
        provider: str = "ollama",
        api_key: str | None = None,
        enable_reasoning: bool = True,
        reasoning_level: str | None = None,
        enable_parse_latency_aggregation: bool = False,
        parse_latency_window_size: int = 200,
        parse_latency_log_every: int = 20,
        enable_call_logging: bool = False,
        database_url: str | None = None,
        model_config_service: ModelConfigService | None = None,
        prompt_service: PromptService | None = None,
    ) -> None:
        self.provider = self._normalize_provider(provider)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.chat_model = chat_model
        self.embedding_model = embedding_model
        self.embedding_dimensions = embedding_dimensions
        self.enable_reasoning = enable_reasoning
        self.reasoning_level = reasoning_level or ("medium" if enable_reasoning else "none")
        self.enable_parse_latency_aggregation = enable_parse_latency_aggregation
        self.parse_latency_window_size = max(1, parse_latency_window_size)
        self.parse_latency_log_every = max(1, parse_latency_log_every)
        self.enable_call_logging = enable_call_logging
        self.postgres_store = PostgresStore(database_url) if database_url else None
        self.model_config_service = model_config_service
        self.prompt_service = prompt_service
        self._matching_frozen = False
        self._owns_client = True
        self._infomaniak_embedding_semaphore = asyncio.Semaphore(1)
        self.before_model_call: Callable[[], Awaitable[None]] | None = None
        self._static_chat_config = ModelRuntimeConfig(
            task="chat",
            provider=self.provider,
            base_url=self.base_url,
            model=self.chat_model,
            api_key=self.api_key,
            reasoning_level=self.reasoning_level,
        )
        self._static_embedding_config = ModelRuntimeConfig(
            task="embedding",
            provider=self.provider,
            base_url=self.base_url,
            model=self.embedding_model,
            api_key=self.api_key,
            reasoning_level=self.reasoning_level,
        )
        self._latency_samples: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=self.parse_latency_window_size)
        )
        self._latency_counts: dict[str, int] = defaultdict(int)
        timeout_value = os.environ.get("GRAPHRAG_CHAT_TIMEOUT_SECONDS", "120")
        try:
            self.chat_timeout_seconds = int(timeout_value)
        except ValueError as error:
            raise ValueError("GRAPHRAG_CHAT_TIMEOUT_SECONDS muss eine positive ganze Zahl sein.") from error
        if self.chat_timeout_seconds <= 0:
            raise ValueError("GRAPHRAG_CHAT_TIMEOUT_SECONDS muss eine positive ganze Zahl sein.")
        self.client = httpx.AsyncClient(timeout=120.0)

    async def freeze_matching(
        self, method: Literal["vector", "ai"], *, connection: psycopg.AsyncConnection[Any] | None = None,
    ) -> tuple[LLMService, dict[str, Any]]:
        task = "embedding" if method == "vector" else "chat"
        runtime = await self.model_config_service.snapshot(task, connection=connection) if self.model_config_service else (
            self._static_embedding_config if method == "vector" else self._static_chat_config
        )
        runtime = replace(
            runtime, base_url=runtime.base_url or self.base_url,
            model=runtime.model or (self.embedding_model if method == "vector" else self.chat_model),
            api_key=runtime.api_key if runtime.api_key is not None else self.api_key,
            reasoning_level=runtime.reasoning_level or self.reasoning_level,
        )
        frozen = copy(self)
        frozen.model_config_service = None
        frozen._matching_frozen = True
        frozen._owns_client = False
        configuration: dict[str, Any] = {
            "provider": runtime.provider, "base_url": runtime.base_url, "model": runtime.model,
        }
        if method == "vector":
            frozen._static_embedding_config = runtime
            frozen.embedding_model = runtime.model
            configuration["dimensions"] = frozen.embedding_dimensions
        else:
            if self.prompt_service is None:
                raise RuntimeError("AI-Matching benoetigt konfigurierte Datenbank-Prompts.")
            frozen._static_chat_config = runtime
            frozen.chat_model = runtime.model
            frozen.prompt_service = await self.prompt_service.snapshot(
                ["matching_rerank", "json_only_response_instruction"], connection=connection,
            )
            prompt = await frozen.prompt_service.get_prompt_record("matching_rerank")
            configuration.update({
                "reasoning_level": runtime.reasoning_level,
                "prompt": prompt["template"], "prompt_version": prompt["version"],
                "fixed_instruction": self.RERANK_INSTRUCTION,
                "json_instruction": await frozen._resolve_json_response_instruction(),
                "generation_parameters": {
                    "temperature": 0, "max_tokens": self.RERANK_OUTPUT_TOKEN_LIMIT,
                    "think": frozen.enable_reasoning if runtime.provider == "ollama" else None,
                },
                "schema_version": "selected-pair-v1",
            })
        return frozen, configuration

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        normalized = provider.strip().lower()
        if normalized == "openai":
            return "openrouter"
        return normalized or "ollama"

    async def _resolve_chat_config(self) -> ModelRuntimeConfig:
        if self.model_config_service is not None:
            return await self.model_config_service.get_chat_model()
        return self._static_chat_config

    async def _resolve_embedding_config(self) -> ModelRuntimeConfig:
        if self.model_config_service is not None:
            return await self.model_config_service.get_embedding_model()
        return self._static_embedding_config

    async def get_embedding_cache_key(self) -> str:
        runtime = await self._resolve_embedding_config()
        configuration = {
            "provider": self._normalize_provider(runtime.provider),
            "base_url": runtime.base_url.rstrip("/"),
            "model": runtime.model,
            "dimensions": self.embedding_dimensions,
        }
        encoded = json.dumps(configuration, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def _resolve_prompt(self, key: str) -> str:
        if self.prompt_service is None:
            raise RuntimeError(
                f"Prompt-Resolver ist nicht konfiguriert. Benötigter Prompt: {key}"
            )
        try:
            return await self.prompt_service.get_prompt(key)
        except PromptNotFoundError as exc:
            raise RuntimeError(f"Pflicht-Prompt fehlt in der Datenbank: {key}") from exc
        except PromptServiceUnavailableError as exc:
            raise RuntimeError(str(exc)) from exc
        except Exception as exc:
            raise RuntimeError(f"Prompt konnte nicht geladen werden: {key}") from exc

    async def _resolve_json_response_instruction(self) -> str:
        return await self._resolve_prompt("json_only_response_instruction")

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    @staticmethod
    def _extract_skill_names(parsed_result: dict[str, Any] | None) -> str | None:
        if not isinstance(parsed_result, dict):
            return None

        skill_items = parsed_result.get("required_skills") or parsed_result.get("skills")
        if not isinstance(skill_items, list):
            return None

        names: list[str] = []
        for skill in skill_items:
            if isinstance(skill, str):
                name = skill.strip()
            elif isinstance(skill, dict):
                name = str(skill.get("name") or skill.get("label") or skill.get("skill") or "").strip()
            else:
                name = ""
            if name and name not in names:
                names.append(name)
        return ", ".join(names) or None

    async def _write_call_log(
        self,
        *,
        model: str,
        feature: str,
        system_prompt: str,
        user_content: str,
        response_text: str | None,
        parsed_result: dict[str, Any] | None,
        duration_ms: float,
        input_tokens: int | None,
        output_tokens: int | None,
        success: bool,
        error_message: str | None,
    ) -> None:
        if not self.enable_call_logging or self.postgres_store is None:
            return

        prompt_payload = json.dumps(
            {
                "model": model,
                "system_prompt": system_prompt,
                "user_content": user_content,
            },
            ensure_ascii=False,
        )
        response_payload = json.dumps({"response": response_text}, ensure_ascii=False) if response_text is not None else None
        parsed_payload = json.dumps(parsed_result, ensure_ascii=False) if parsed_result is not None else None
        skills_payload = self._extract_skill_names(parsed_result)
        prompt_hash = hashlib.sha256(prompt_payload.encode("utf-8")).hexdigest()[:16]

        await self.postgres_store.write_ai_log(
            (
                None,
                feature,
                self.chat_model,
                None,
                prompt_hash,
                prompt_payload,
                response_payload,
                parsed_payload,
                skills_payload,
                int(duration_ms),
                input_tokens,
                output_tokens,
                1 if success else 0,
                error_message,
            )
        )

    async def _generate_json(
        self,
        system_prompt: str,
        user_content: str,
        *,
        num_predict: int = 1200,
        required_keys: tuple[str, ...] = (),
        preferred_keys: tuple[str, ...] = (),
        min_preferred_key_matches: int = 0,
        call_context: str | None = None,
        use_reasoning: bool | None = None,
        _auth_retry: bool = False,
        _chat_config_override: ModelRuntimeConfig | None = None,
    ) -> dict[str, Any]:
        def _matches_required_keys(payload_obj: dict[str, Any]) -> bool:
            if not required_keys:
                return True
            return all(key in payload_obj for key in required_keys)

        def _extract_json_objects(raw: str | None) -> list[dict[str, Any]]:
            objects: list[dict[str, Any]] = []
            if not isinstance(raw, str):
                return objects
            text = raw.strip()
            if not text:
                return objects
            try:
                parsed_text = json.loads(text)
                if isinstance(parsed_text, dict):
                    objects.append(parsed_text)
            except json.JSONDecodeError:
                pass

            start = text.find("{")
            while start != -1:
                depth = 0
                for idx in range(start, len(text)):
                    char = text[idx]
                    if char == "{":
                        depth += 1
                    elif char == "}":
                        depth -= 1
                        if depth == 0:
                            fragment = text[start : idx + 1]
                            try:
                                parsed_fragment = json.loads(fragment)
                                if isinstance(parsed_fragment, dict):
                                    objects.append(parsed_fragment)
                            except json.JSONDecodeError:
                                break
                start = text.find("{", start + 1)

            # Deduplicate by serialized representation while preserving order.
            deduped: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in objects:
                marker = json.dumps(item, sort_keys=True, ensure_ascii=True)
                if marker in seen:
                    continue
                seen.add(marker)
                deduped.append(item)
            return deduped

        def _best_match(objects: list[dict[str, Any]]) -> dict[str, Any] | None:
            if not objects:
                return None
            matching = [obj for obj in objects if _matches_required_keys(obj)]
            if not matching:
                return None

            def _score(obj: dict[str, Any]) -> tuple[int, int]:
                preferred_match_count = sum(1 for key in preferred_keys if key in obj)
                return preferred_match_count, len(obj)

            if preferred_keys and min_preferred_key_matches > 0:
                matching = [
                    obj for obj in matching if sum(1 for key in preferred_keys if key in obj) >= min_preferred_key_matches
                ]
                if not matching:
                    return None

            return max(matching, key=_score)

        chat_config = _chat_config_override or await self._resolve_chat_config()
        provider = chat_config.provider
        base_url = chat_config.base_url or self.base_url
        chat_model = chat_config.model or self.chat_model
        api_key = chat_config.api_key if chat_config.api_key is not None else self.api_key
        reasoning_level = chat_config.reasoning_level or self.reasoning_level

        if provider == "openrouter":
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            request_url = f"{_openai_api_base_url(base_url)}/chat/completions"
            effective_reasoning_level = "none" if use_reasoning is False else reasoning_level
            user_message = (
                f"{await self._resolve_json_response_instruction()}\n\nEingabe:\n{user_content}"
            )
            qwen_non_thinking = (
                effective_reasoning_level == "none"
                and "qwen" in chat_model.casefold()
            )
            if qwen_non_thinking:
                user_message += "\n/no_think"
            request_body = {
                "model": chat_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                "temperature": 0,
                "max_tokens": num_predict,
                # "exclude" only hides reasoning from the response but still burns completion
                # tokens on hidden thinking, which can truncate the requested JSON.
                "reasoning": (
                    {"enabled": False}
                    if effective_reasoning_level == "none"
                    else {"effort": effective_reasoning_level}
                ),
            }
            if qwen_non_thinking:
                request_body["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            headers = {}
            request_url = f"{base_url}/api/chat"
            request_body = {
                "model": chat_model,
                "think": self.enable_reasoning if use_reasoning is None else use_reasoning,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": (
                            f"{await self._resolve_json_response_instruction()}\n\n"
                            f"Eingabe:\n{user_content}"
                        ),
                    },
                ],
                "format": "json",
                "stream": False,
                "options": {
                    "temperature": 0,
                    "num_predict": num_predict,
                },
            }
        start = perf_counter()
        feature = call_context or "llm-call"
        response_text_for_log: str | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None

        try:
            if self.before_model_call is not None:
                await self.before_model_call()
            response = await self.client.post(
                request_url,
                headers=headers,
                json=request_body,
                timeout=self.chat_timeout_seconds,
            )
            if getattr(response, "status_code", None) == 401 and not _auth_retry and self.model_config_service is not None:
                self.model_config_service.invalidate("chat")
                refreshed_config = await self._resolve_chat_config()
                if refreshed_config != chat_config:
                    return await self._generate_json(
                        system_prompt,
                        user_content,
                        num_predict=num_predict,
                        required_keys=required_keys,
                        preferred_keys=preferred_keys,
                        min_preferred_key_matches=min_preferred_key_matches,
                        call_context=call_context,
                        use_reasoning=use_reasoning,
                        _auth_retry=True,
                        _chat_config_override=refreshed_config,
                    )
            response.raise_for_status()

            payload = response.json()
            message = payload.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            response_text = payload.get("response")
            thinking = message.get("thinking") if isinstance(message, dict) else None
            usage = payload.get("usage") if isinstance(payload, dict) else None
            if isinstance(usage, dict):
                input_tokens = usage.get("prompt_tokens")
                output_tokens = usage.get("completion_tokens")

            if provider == "openrouter":
                choice = (payload.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = message.get("content")
                if isinstance(content, list):
                    content = "\n".join(
                        part.get("text", "") if isinstance(part, dict) else str(part)
                        for part in content
                    )
                reasoning_details = message.get("reasoning_details") or choice.get("reasoning_details") or []
                reasoning_parts = [
                    part.get("text", "")
                    for part in reasoning_details
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ]
                thinking = message.get("reasoning") or choice.get("reasoning") or "\n".join(reasoning_parts)
                response_text = None

            response_text_for_log = (
                response_text
                if isinstance(response_text, str)
                else content
                if isinstance(content, str)
                else thinking
                if isinstance(thinking, str)
                else None
            )

            non_reasoning_objects: list[dict[str, Any]] = []
            for raw in (content, response_text):
                non_reasoning_objects.extend(_extract_json_objects(raw))

            best_non_reasoning = _best_match(non_reasoning_objects)
            if best_non_reasoning is not None:
                await self._write_call_log(
                    model=chat_model,
                    feature=feature,
                    system_prompt=system_prompt,
                    user_content=user_content,
                    response_text=response_text_for_log,
                    parsed_result=best_non_reasoning,
                    duration_ms=(perf_counter() - start) * 1000,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    success=True,
                    error_message=None,
                )
                return best_non_reasoning

            thinking_objects = _extract_json_objects(thinking)
            best_thinking = _best_match(thinking_objects)
            if best_thinking is not None:
                logger.warning("ai_json_from_thinking_fallback provider=%s", provider)
                await self._write_call_log(
                    model=chat_model,
                    feature=feature,
                    system_prompt=system_prompt,
                    user_content=user_content,
                    response_text=response_text_for_log,
                    parsed_result=best_thinking,
                    duration_ms=(perf_counter() - start) * 1000,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    success=True,
                    error_message=None,
                )
                return best_thinking

            if not isinstance(content, str) and not isinstance(response_text, str) and not isinstance(thinking, str):
                err = payload.get("error")
                if isinstance(err, str) and err.strip():
                    raise ValueError(f"{provider} error: {err}")
                raise ValueError(f"{provider} returned no JSON response content")
            raise ValueError(f"{provider} returned no usable JSON response")
        except Exception as exc:
            await self._write_call_log(
                model=chat_model,
                feature=feature,
                system_prompt=system_prompt,
                user_content=user_content,
                response_text=response_text_for_log,
                parsed_result=None,
                duration_ms=(perf_counter() - start) * 1000,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                success=False,
                error_message=str(exc),
            )
            raise

    def _normalize_embedding(self, embedding: list[float]) -> list[float]:
        if len(embedding) >= self.embedding_dimensions:
            return embedding[: self.embedding_dimensions]
        return embedding + [0.0] * (self.embedding_dimensions - len(embedding))

    def _deterministic_fallback_embedding(self, payload_text: str) -> list[float]:
        values: list[float] = []
        seed = hashlib.sha256(payload_text.encode("utf-8")).digest()
        counter = 0
        while len(values) < self.embedding_dimensions:
            block = hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
            for idx in range(0, len(block), 4):
                chunk = block[idx : idx + 4]
                as_int = int.from_bytes(chunk, "big", signed=False)
                values.append((as_int / 4294967295.0) * 2.0 - 1.0)
                if len(values) >= self.embedding_dimensions:
                    break
            counter += 1
        return values

    @staticmethod
    def _p95(values: list[float]) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
        return ordered[index]

    def _record_parse_latency(self, parse_type: str, elapsed_ms: float) -> None:
        if not self.enable_parse_latency_aggregation:
            return
        samples = self._latency_samples[parse_type]
        samples.append(elapsed_ms)
        self._latency_counts[parse_type] += 1
        count = self._latency_counts[parse_type]
        if count % self.parse_latency_log_every != 0:
            return

        sample_list = list(samples)
        avg = sum(sample_list) / len(sample_list)
        p95 = self._p95(sample_list)
        logger.warning(
            "parse_latency_agg type=%s count=%d window=%d avg_ms=%.1f p95_ms=%.1f",
            parse_type,
            count,
            len(sample_list),
            avg,
            p95,
        )

    @staticmethod
    def _is_unreliable_candidate_name(value: str | None) -> bool:
        if value is None:
            return True
        name = value.strip()
        if len(name) < 3:
            return True

        lowered = name.lower()
        blocked = {
            "unknown",
            "candidate",
            "cv",
            "curriculum vitae",
            "lebenslauf",
            "resume",
            "profile",
            "profil",
            "n/a",
        }
        if any(token in lowered for token in blocked):
            return True
        if any(ch.isdigit() for ch in name):
            return True
        if "@" in name:
            return True
        # Das Modell gibt statt des Namens gelegentlich die Berufsbezeichnung
        # zurueck ("Senior .NET Core Developer"). Das fiel bisher durch, weil
        # keines der obigen Woerter vorkommt - der Bewerber hiess dann so.
        #
        # Bewusst nur Begriffe, die praktisch nie ein Nachname sind: viele
        # deutsche Nachnamen SIND Berufsbezeichnungen (Koch, Schneider, Bauer,
        # Weber, Mueller, Fischer, Richter), die duerfen hier nicht auftauchen.
        # Ein Fehlalarm ist ungefaehrlich - die Aufrufstelle ersetzt den Namen
        # nur, wenn die Wiederherstellung etwas Brauchbares liefert - aber er
        # kostet einen zusaetzlichen Modellaufruf.
        if _ROLE_TITLE_PATTERN.search(lowered):
            return True
        return False

    @staticmethod
    def _infer_candidate_name_from_text(raw_text: str) -> str | None:
        # Common CV pattern: "Name: Firstname Lastname"
        name_label_match = re.search(
            r"(?im)\bname\s*:\s*([A-Za-zÀ-ÖØ-öø-ÿ'\-]+(?:\s+[A-Za-zÀ-ÖØ-öø-ÿ'\-]+){1,3})\b",
            raw_text,
        )
        if name_label_match:
            return name_label_match.group(1).strip()

        # Common heading pattern with separators, e.g. "... — Stefan Baumgartner"
        dashed_match = re.search(
            r"(?m)[—\-]\s*([A-Za-zÀ-ÖØ-öø-ÿ'\-]+(?:\s+[A-Za-zÀ-ÖØ-öø-ÿ'\-]+){1,3})\s*$",
            raw_text,
        )
        if dashed_match:
            return dashed_match.group(1).strip()

        skip_tokens = {
            "curriculum vitae",
            "lebenslauf",
            "resume",
            "profile",
            "profil",
            "summary",
            "experience",
            "education",
            "skills",
            "contact",
            "kontakt",
            "expérience",
            "formation",
            "compétences",
            "langues",
            "à propos",
            "esperienza",
            "formazione",
            "competenze",
            "profilo",
        }
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        for line in lines[:20]:
            candidate = re.sub(r"\s+", " ", line)
            lowered = candidate.lower()
            if lowered in skip_tokens or any(token in lowered for token in skip_tokens):
                continue
            if len(candidate) < 3 or len(candidate) > 80:
                continue
            if re.search(r"\d|@|https?://|www\.", candidate, flags=re.IGNORECASE):
                continue
            if not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ'\- ]+", candidate):
                continue

            parts = [part for part in candidate.split(" ") if part]
            if 2 <= len(parts) <= 4:
                return " ".join(parts)
        return None

    @staticmethod
    def _normalize_candidate_skills(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, str):
            values: list[Any] = re.split(r"[,;|\n]+", value)
        elif isinstance(value, list):
            values = value
        else:
            return []

        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in values:
            if isinstance(item, str):
                name = item.strip()
                skill: dict[str, Any] = {"name": name}
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("skill") or item.get("skill_name") or "").strip()
                skill = {**item, "name": name}
            else:
                continue
            marker = name.casefold()
            if not name or marker in seen:
                continue
            seen.add(marker)
            category = skill.get("category")
            skill["category"] = category if category in {"HardSkill", "SoftSkill"} else None
            normalized.append(skill)
        return normalized

    @classmethod
    def _extract_candidate_skills_from_text(cls, raw_text: str) -> list[dict[str, Any]]:
        known_skills = (
            "Python", "Java", "JavaScript", "TypeScript", "C#", ".NET", "C++", "Go", "Rust",
            "SQL", "PostgreSQL", "MySQL", "MongoDB", "Redis", "AWS", "Azure", "GCP", "Docker",
            "Kubernetes", "Terraform", "Linux", "Git", "React", "Angular", "Vue", "Node.js",
            "FastAPI", "Django", "Spring", "SAP", "Salesforce", "Power BI", "Excel", "Jira",
        )
        lowered_text = raw_text.casefold()
        return [{"name": skill} for skill in known_skills if re.search(rf"(?<!\w){re.escape(skill.casefold())}(?!\w)", lowered_text)]

    @staticmethod
    def _find_date_range_near(raw_text: str, *needles: str | None) -> tuple[str | None, str | None, bool]:
        """Find a 'YYYY-YYYY' or 'YYYY-heute' style date range on a line mentioning one of the needles."""
        candidates = [needle.strip().lower() for needle in needles if isinstance(needle, str) and needle.strip()]
        if not candidates:
            return None, None, False

        for line in raw_text.splitlines():
            lowered_line = line.lower()
            if not any(needle in lowered_line for needle in candidates):
                continue
            match = _DATE_RANGE_PATTERN.search(line)
            if not match:
                continue
            start_year, end_token = match.group(1), match.group(2)
            from_date = f"{start_year}-01"
            if end_token.lower() in _CURRENT_DATE_TOKENS:
                return from_date, None, True
            return from_date, f"{end_token}-01", False
        return None, None, False

    async def parse_candidate_cv(self, raw_text: str) -> CandidateProfileExtraction:
        start = perf_counter()
        parsing_method = "llm"
        try:
            parsed = await self._generate_json(
                system_prompt=await self._resolve_prompt(
                    "candidate_profile_extraction",
                ),
                user_content=raw_text,
                num_predict=3200,
                required_keys=("name",),
                preferred_keys=(
                    "name",
                    "location",
                    "experience_years",
                    "salary_expectation",
                    "skills",
                    "languages",
                    "educations",
                    "industries",
                    "preferred_roles",
                    "work_history",
                    "education_history",
                ),
                min_preferred_key_matches=0,
                use_reasoning=False,
            )
        except Exception as exc:
            logger.exception(
                "parse_candidate_cv primary LLM extraction failed provider=%s base_url=%s model=%s raw_chars=%d",
                self.provider,
                self.base_url,
                self.chat_model,
                len(raw_text),
            )
            raise RuntimeError(
                f"Candidate CV parsing failed during primary LLM extraction ({type(exc).__name__}: {exc})"
            ) from exc

        if not isinstance(parsed, dict):
            logger.error(
                "parse_candidate_cv returned non-object payload provider=%s base_url=%s model=%s raw_chars=%d result_type=%s",
                self.provider,
                self.base_url,
                self.chat_model,
                len(raw_text),
                type(parsed).__name__,
            )
            raise RuntimeError(
                f"Candidate CV parsing failed: expected JSON object from LLM, got {type(parsed).__name__}"
            )
        if not parsed.get("name"):
            parsed["name"] = self._infer_candidate_name_from_text(raw_text) or "Unknown Candidate"
        parsed["skills"] = self._normalize_candidate_skills(parsed.get("skills"))
        if not parsed["skills"]:
            parsed["skills"] = self._extract_candidate_skills_from_text(raw_text)
            if parsed["skills"]:
                logger.warning("parse_candidate_cv: recovered skills from raw CV text count=%d", len(parsed["skills"]))
        if not isinstance(parsed.get("work_history"), list):
            parsed["work_history"] = []
        if not isinstance(parsed.get("education_history"), list):
            parsed["education_history"] = []
        parsed["parsing_method"] = parsing_method
        try:
            result = CandidateProfileExtraction.model_validate(parsed)
        except Exception as exc:
            logger.exception(
                "parse_candidate_cv validation failed provider=%s base_url=%s model=%s raw_chars=%d parsed_keys=%s",
                self.provider,
                self.base_url,
                self.chat_model,
                len(raw_text),
                sorted(parsed.keys()),
            )
            raise RuntimeError(
                f"Candidate CV parsing failed during validation ({type(exc).__name__}: {exc})"
            ) from exc
        if self._is_unreliable_candidate_name(result.name):
            recovered_name = self._infer_candidate_name_from_text(raw_text)
            if not self._is_unreliable_candidate_name(recovered_name):
                logger.info("parse_candidate_cv: recovered candidate name from CV text")
                result.name = recovered_name

        if not result.work_history:
            recovered_work_history = recover_work_history_from_text(raw_text)
            if recovered_work_history:
                    result.work_history = [WorkHistoryExtraction(**entry) for entry in recovered_work_history]
                    first_entry = result.work_history[0]
                    if not result.current_employer and first_entry.employer:
                        result.current_employer = first_entry.employer
                    if not result.current_position and first_entry.position:
                        result.current_position = first_entry.position
                    if not result.experience:
                        result.experience = "\n".join(
                            filter(
                                None,
                                (
                                    ", ".join(filter(None, (entry.position, entry.employer)))
                                    for entry in result.work_history[:3]
                                ),
                            )
                        )

        if not result.education_history:
            recovered_education_history = recover_education_history_from_text(raw_text)
            if recovered_education_history:
                    result.education_history = [EducationHistoryExtraction(**entry) for entry in recovered_education_history]

        for entry in result.work_history:
            if entry.from_date is not None:
                continue
            from_date, to_date, is_current = self._find_date_range_near(raw_text, entry.position, entry.employer)
            if from_date:
                entry.from_date = from_date
                if is_current:
                    entry.is_current = True
                elif to_date and entry.to_date is None:
                    entry.to_date = to_date

        for entry in result.education_history:
            if entry.from_date is not None:
                continue
            from_date, to_date, _ = self._find_date_range_near(
                raw_text, entry.degree, entry.institution, entry.field_of_study
            )
            if from_date:
                entry.from_date = from_date
                if to_date and entry.to_date is None:
                    entry.to_date = to_date

        elapsed_ms = (perf_counter() - start) * 1000
        logger.warning(
            "parse_candidate_cv completed in %.1f ms (input_chars=%d, skills=%d, languages=%d, educations=%d, "
            "industries=%d, work_history=%d, education_history=%d, parsing_method=%s)",
            elapsed_ms,
            len(raw_text),
            len(result.skills),
            len(result.languages),
            len(result.educations),
            len(result.industries),
            len(result.work_history),
            len(result.education_history),
            result.parsing_method,
        )
        self._record_parse_latency("candidate", elapsed_ms)
        return result

    async def extract_job_skills(self, raw_text: str) -> list[JobSkillExtraction]:
        parsed = await self._generate_json(
            system_prompt=(
                "Extrahiere aus dem Text ausschließlich konkrete, ausdrücklich belegte berufliche Skills. "
                "Gib nur ein gültiges JSON-Objekt mit dem Schlüssel required_skills zurück. "
                "Jeder Eintrag ist ein kurzes Skill-Label mit name, category (HardSkill, SoftSkill oder null) "
                "und priority (Mandatory oder NiceToHave). Keine ganzen Sätze, Werbetexte, Aufgabenbeschreibungen, "
                "Kontaktangaben oder allgemeinen Arbeitsbedingungen als Skills ausgeben. "
                "Nenne einzelne relevante Fachkenntnisse, Werkzeuge, Methoden und klar benannte Kompetenzen. "
                "Wenn der Text keine Skills nennt, gib required_skills als leeres Array zurück."
            ),
            user_content=raw_text,
            num_predict=2048,
            required_keys=("required_skills",),
            preferred_keys=("required_skills",),
            call_context="job-skill-extraction",
            use_reasoning=False,
        )
        return [
            JobSkillExtraction.model_validate(skill)
            for skill in _normalize_job_skill_items(parsed.get("required_skills"))
        ]

    async def parse_job_description(self, raw_text: str) -> JobProfileExtraction:
        start = perf_counter()
        def _fallback_job_title(text: str) -> str:
            lines = [line.strip() for line in re.split(r"\r?\n", text) if line.strip()]
            for line in lines:
                normalized = re.sub(r"\s+", " ", line).strip(" -*•\t")
                if not normalized:
                    continue
                if len(normalized) > 120:
                    continue
                lowered = normalized.lower()
                if lowered in {"anforderungen", "requirements", "beschreibung", "description", "über uns", "about us"}:
                    continue
                if re.match(r"^(anforderungen|requirements|beschreibung|description|über uns|about us)\b", lowered):
                    continue
                for separator in (" with ", " for "):
                    if separator in lowered and len(normalized.split()) > 3:
                        normalized = normalized[: lowered.index(separator)].strip()
                        lowered = normalized.lower()
                if len(normalized.split()) >= 2:
                    return normalized
            return "Unknown Job"

        minimal_profile = {
            "title": _fallback_job_title(raw_text),
            "company": None,
            "recruiter_company": None,
            "employer_company": None,
            "location": None,
            "employment_type": None,
            "department": None,
            "about_us": "",
            "description": "",
            "requirements": "",
            "benefits": "",
            "required_skills": [],
            "required_languages": [],
            "required_degrees": [],
            "industries": [],
        }
        try:
            parsed = await self._generate_json(
                system_prompt=await self._resolve_prompt(
                    "job_profile_extraction",
                ),
                user_content=raw_text,
                num_predict=self.JOB_PROFILE_OUTPUT_TOKEN_LIMIT,
                required_keys=(
                    "title",
                    "required_skills",
                ),
                call_context="job-parser",
                preferred_keys=(
                    "title",
                    "company",
                    "location",
                    "employment_type",
                    "department",
                    "required_skills",
                    "required_languages",
                    "required_degrees",
                    "industries",
                ),
                min_preferred_key_matches=0,
                use_reasoning=False,
            )
        except Exception as exc:
            logger.warning("parse_job_description: full parse failed, trying lightweight fallback: %s", exc)
            try:
                parsed = await self._generate_json(
                    system_prompt=await self._resolve_prompt(
                        "job_profile_extraction_lightweight",
                    ),
                    user_content=raw_text,
                    num_predict=self.JOB_PROFILE_LIGHTWEIGHT_OUTPUT_TOKEN_LIMIT,
                    required_keys=("title", "required_skills"),
                    call_context="job-parser",
                    preferred_keys=("title", "company", "location", "required_skills", "required_languages"),
                    min_preferred_key_matches=0,
                    use_reasoning=False,
                )

                parsed = {
                    "title": parsed.get("title") or "Unknown Job",
                    "company": parsed.get("company"),
                    "recruiter_company": parsed.get("recruiter_company"),
                    "employer_company": parsed.get("employer_company"),
                    "location": parsed.get("location"),
                    "employment_type": parsed.get("employment_type"),
                    "department": parsed.get("department"),
                    "about_us": parsed.get("about_us") or "",
                    "description": parsed.get("description") or "",
                    "requirements": parsed.get("requirements") or "",
                    "benefits": parsed.get("benefits") or "",
                    "required_skills": (
                        parsed.get("required_skills") if isinstance(parsed.get("required_skills"), list) else []
                    ),
                    "required_languages": (
                        parsed.get("required_languages") if isinstance(parsed.get("required_languages"), list) else []
                    ),
                    "required_degrees": (
                        parsed.get("required_degrees") if isinstance(parsed.get("required_degrees"), list) else []
                    ),
                    "industries": parsed.get("industries") if isinstance(parsed.get("industries"), list) else [],
                }
            except Exception as fallback_exc:
                logger.warning(
                    "parse_job_description: lightweight fallback also failed: %s",
                    fallback_exc,
                )
                raise RuntimeError(
                    "Die KI lieferte auch nach einem vereinfachten zweiten Versuch kein gültiges Stellenprofil. "
                    "Es wurde kein leeres Stellenprofil gespeichert."
                ) from fallback_exc

        if not isinstance(parsed, dict):
            logger.warning(
                "parse_job_description: non-object parser output, using text-derived minimal profile: %s",
                type(parsed).__name__,
            )
            parsed = minimal_profile

        parsed['required_skills'] = _normalize_job_skill_items(parsed.get('required_skills'))

        try:
            result = JobProfileExtraction.model_validate(parsed)
        except Exception as exc:
            logger.warning(
                "parse_job_description: validation failed, using text-derived minimal profile: %s",
                exc,
            )
            result = JobProfileExtraction.model_validate(minimal_profile)
        elapsed_ms = (perf_counter() - start) * 1000
        logger.warning(
            "parse_job_description completed in %.1f ms (input_chars=%d, required_skills=%d, required_languages=%d, required_degrees=%d, industries=%d)",
            elapsed_ms,
            len(raw_text),
            len(result.required_skills),
            len(result.required_languages),
            len(result.required_degrees),
            len(result.industries),
        )
        self._record_parse_latency("job", elapsed_ms)
        return result

    @staticmethod
    def _embedding_payload_text(payload: dict[str, Any], *, compact_profile: bool) -> str:
        if not compact_profile:
            return json.dumps(payload, sort_keys=True, ensure_ascii=True)

        def item_names(field: str) -> list[str]:
            items = payload.get(field)
            if isinstance(items, str):
                items = re.split(r"[,;\n]", items)
            if not isinstance(items, list):
                return []

            names: list[str] = []
            for item in items[:12]:
                if isinstance(item, str):
                    name = item
                elif isinstance(item, dict):
                    name = item.get("name") or item.get("skill") or item.get("text")
                    if not name:
                        name = " ".join(
                            str(item.get(key) or "")
                            for key in ("level", "field_of_study")
                        )
                else:
                    continue
                normalized = " ".join(str(name).split()).strip()
                if normalized:
                    names.append(normalized[:40])
            return names

        if "required_skills" in payload:
            fields = (
                ("Role", payload.get("title")),
                ("Location", payload.get("location")),
                ("Type", payload.get("employment_type")),
                ("Skills", ", ".join(item_names("required_skills"))),
                ("Languages", ", ".join(item_names("required_languages"))),
                ("Education", ", ".join(item_names("required_degrees"))),
                ("Industries", ", ".join(item_names("industries"))),
            )
        elif "skills" in payload:
            fields = (
                ("Role", payload.get("current_position")),
                ("Preferred roles", ", ".join(item_names("preferred_roles"))),
                ("Location", payload.get("location")),
                ("Experience years", payload.get("experience_years")),
                ("Skills", ", ".join(item_names("skills"))),
                ("Languages", ", ".join(item_names("languages"))),
                ("Education", ", ".join(item_names("educations"))),
                ("Industries", ", ".join(item_names("industries"))),
            )
        else:
            return json.dumps(payload, sort_keys=True, ensure_ascii=True)

        parts = [
            f"{label}: {' '.join(str(value).split()).strip()}"
            for label, value in fields
            if value is not None and str(value).strip()
        ]
        return " | ".join(parts)[:255]

    async def create_embedding(self, payload: dict[str, Any], *, allow_fallback: bool = True) -> list[float]:
        embedding_config = await self._resolve_embedding_config()
        provider = embedding_config.provider
        base_url = embedding_config.base_url or self.base_url
        embedding_model = embedding_config.model or self.embedding_model
        api_key = embedding_config.api_key if embedding_config.api_key is not None else self.api_key
        normalized_embedding_model = re.sub(r"[^a-z0-9]", "", embedding_model.casefold())
        compact_profile = "minilm" in normalized_embedding_model and "l12" in normalized_embedding_model
        payload_text = self._embedding_payload_text(payload, compact_profile=compact_profile)
        logger.info(
            "embedding_call provider=%s model=%s allow_fallback=%s api_key_configured=%s payload_keys=%s entity=%s name=%s",
            provider,
            embedding_model,
            allow_fallback,
            bool(api_key),
            sorted(payload.keys()),
            payload.get("entity"),
            payload.get("name"),
        )
        can_fallback = not self._matching_frozen and (allow_fallback or provider == "ollama")
        max_attempts = 3
        auth_refresh_attempted = False
        for attempt in range(1, max_attempts + 1):
            try:
                async def send_request() -> httpx.Response:
                    if self.before_model_call is not None:
                        await self.before_model_call()
                    if provider == "openrouter":
                        return await self.client.post(
                            f"{_openai_api_base_url(base_url)}/embeddings",
                            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                            json={"model": embedding_model, "input": payload_text},
                        )
                    return await self.client.post(
                        f"{base_url}/api/embeddings",
                        json={"model": embedding_model, "prompt": payload_text},
                    )

                if provider == "openrouter" and urlsplit(base_url).hostname == "api.infomaniak.com":
                    async with self._infomaniak_embedding_semaphore:
                        response = await send_request()
                else:
                    response = await send_request()
                response.raise_for_status()
                data = response.json()
                embedding = data.get("embedding")
                if provider == "openrouter":
                    embedding = (data.get("data") or [{}])[0].get("embedding")
                if isinstance(embedding, list) and embedding:
                    return self._normalize_embedding([float(item) for item in embedding])
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code if exc.response is not None else None
                if (
                    status_code == 401
                    and not auth_refresh_attempted
                    and self.model_config_service is not None
                ):
                    self.model_config_service.invalidate("embedding")
                    refreshed_config = await self._resolve_embedding_config()
                    if refreshed_config != embedding_config:
                        embedding_config = refreshed_config
                        provider = embedding_config.provider
                        base_url = embedding_config.base_url or self.base_url
                        embedding_model = embedding_config.model or self.embedding_model
                        api_key = embedding_config.api_key if embedding_config.api_key is not None else self.api_key
                        auth_refresh_attempted = True
                        logger.warning(
                            "embedding_config_refreshed_after_unauthorized provider=%s model=%s api_key_configured=%s",
                            provider,
                            embedding_model,
                            bool(api_key),
                        )
                        continue
                should_retry = attempt < max_attempts and (
                    status_code == 429
                    or (not self._matching_frozen and status_code in {500, 502, 503, 504})
                )
                if should_retry:
                    retry_after = exc.response.headers.get("Retry-After")
                    try:
                        delay_seconds = max(0.0, float(retry_after)) if retry_after is not None else 0.75 * attempt
                    except ValueError:
                        delay_seconds = 0.75 * attempt
                    logger.warning(
                        "embedding_retry provider=%s model=%s attempt=%s/%s status=%s delay=%.2fs",
                        provider,
                        embedding_model,
                        attempt,
                        max_attempts,
                        status_code,
                        delay_seconds,
                    )
                    await asyncio.sleep(delay_seconds)
                    continue
                if not can_fallback:
                    error_message = ""
                    try:
                        error_payload = exc.response.json()
                        error_value = error_payload.get("error") if isinstance(error_payload, dict) else None
                        if isinstance(error_value, dict):
                            error_message = error_value.get("message", "")
                        elif isinstance(error_value, str):
                            error_message = error_value
                        elif isinstance(error_payload, dict):
                            error_message = error_payload.get("message", "")
                    except (ValueError, AttributeError):
                        pass
                    error_message = " ".join(str(error_message).split())[:300]
                    status_detail = f", status={status_code}" if status_code is not None else ""
                    message_detail = f": {error_message}" if error_message else ""
                    raise RuntimeError(
                        f"Embedding generation failed for provider={provider}, model={embedding_model}"
                        f"{status_detail}{message_detail}"
                    ) from exc
                logger.warning("embedding_fallback provider=%s model=%s: %s", provider, embedding_model, exc)
                return self._deterministic_fallback_embedding(payload_text)
            except Exception as exc:
                if not can_fallback:
                    raise RuntimeError(
                        f"Embedding generation failed for provider={provider}, model={embedding_model}"
                    ) from exc
                logger.warning("embedding_fallback provider=%s model=%s: %s", provider, embedding_model, exc)
                return self._deterministic_fallback_embedding(payload_text)

        if not can_fallback:
            raise RuntimeError(
                f"Embedding generation returned no vector for provider={provider}, model={embedding_model}"
            )
        return self._deterministic_fallback_embedding(payload_text)

    async def rerank_candidates(
        self,
        job_profile: dict[str, Any],
        candidates: list[dict[str, Any]],
    ) -> LLMRerankResponse:
        parsed = await self._generate_json(
            system_prompt=f"{await self._resolve_prompt('matching_rerank')}\n\n{self.RERANK_INSTRUCTION}",
            user_content=json.dumps(
                {
                    "job_profile": job_profile,
                    "candidates": candidates,
                },
                ensure_ascii=True,
            ),
            num_predict=self.RERANK_OUTPUT_TOKEN_LIMIT,
            required_keys=("ranked_candidates",),
            call_context="matching-rerank",
        )
        validated = LLMRerankResponse.model_validate(parsed)
        validated.ranked_candidates.sort(key=lambda item: item.score, reverse=True)
        return validated
