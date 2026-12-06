from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.llm import LLMService
from services.model_config import ModelRuntimeConfig


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self._payload


@pytest.mark.anyio
async def test_chat_request_uses_configured_timeout(monkeypatch) -> None:
    monkeypatch.setenv("GRAPHRAG_CHAT_TIMEOUT_SECONDS", "300")
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Return valid JSON only."
    service = LLMService(
        base_url="http://local",
        chat_model="chat-model",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        prompt_service=prompt_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["timeout"] = timeout
        return FakeResponse({"message": {"content": '{"name":"Ada"}'}})

    service.client.post = fake_post

    try:
        result = await service._generate_json("System prompt", "Input", required_keys=("name",))
    finally:
        await service.close()

    assert result == {"name": "Ada"}
    assert captured["timeout"] == 300


@pytest.mark.anyio
async def test_extract_job_skills_requests_compact_structured_output() -> None:
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Antworte ausschließlich mit gültigem JSON."
    service = LLMService(
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        chat_model="Qwen/Qwen3.8-27B-FP8",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        provider="openrouter",
        api_key="test-key",
        prompt_service=prompt_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return FakeResponse({
            "choices": [{
                "message": {
                    "content": (
                        '{"required_skills":[{"name":"Stahlbetonbau","category":"HardSkill",'
                        '"priority":"Mandatory"},{"name":"Teamarbeit","category":"SoftSkill",'
                        '"priority":"NiceToHave"}]}'
                    )
                }
            }]
        })

    service.client.post = fake_post
    try:
        skills = await service.extract_job_skills(
            "Gesucht wird ein Eisenleger mit Kenntnissen im Stahlbetonbau und Teamarbeit."
        )
    finally:
        await service.close()

    assert [(skill.name, skill.category, skill.priority) for skill in skills] == [
        ("Stahlbetonbau", "HardSkill", "Mandatory"),
        ("Teamarbeit", "SoftSkill", "NiceToHave"),
    ]
    assert captured["json"]["max_tokens"] == 2048
    assert "required_skills" in captured["json"]["messages"][0]["content"]
    assert captured["json"]["reasoning"] == {"enabled": False}
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["json"]["messages"][1]["content"].endswith("/no_think")


@pytest.mark.anyio
async def test_saved_no_reasoning_level_disables_qwen_thinking() -> None:
    config_service = AsyncMock()
    config_service.get_chat_model.return_value = ModelRuntimeConfig(
        task="chat",
        provider="openrouter",
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        model="Qwen/Qwen3.8-27B-FP8",
        api_key="test-key",
        reasoning_level="none",
    )
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Return valid JSON only."
    service = LLMService(
        base_url="http://ignored",
        chat_model="fallback-chat",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        model_config_service=config_service,
        prompt_service=prompt_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return FakeResponse({"choices": [{"message": {"content": '{"ok": true}'}}]})

    service.client.post = fake_post
    try:
        result = await service._generate_json("Return one field", "Test")
    finally:
        await service.close()

    assert result == {"ok": True}
    assert captured["json"]["reasoning"] == {"enabled": False}
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["json"]["messages"][1]["content"].endswith("/no_think")


@pytest.mark.parametrize("timeout_value", ["0", "-1", "invalid"])
def test_chat_timeout_rejects_invalid_values(monkeypatch, timeout_value: str) -> None:
    monkeypatch.setenv("GRAPHRAG_CHAT_TIMEOUT_SECONDS", timeout_value)

    with pytest.raises(ValueError, match="GRAPHRAG_CHAT_TIMEOUT_SECONDS"):
        LLMService(
            base_url="http://local",
            chat_model="chat-model",
            embedding_model="embedding-model",
            embedding_dimensions=3,
        )


@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1/embeddings"),
        (
            "https://api.infomaniak.com/2/ai/114669/openai",
            "https://api.infomaniak.com/2/ai/114669/openai/v1/embeddings",
        ),
    ],
)
@pytest.mark.anyio
async def test_create_embedding_uses_dynamic_model_config(base_url: str, expected_url: str) -> None:
    config_service = AsyncMock()
    config_service.get_embedding_model.return_value = ModelRuntimeConfig(
        task="embedding",
        provider="openrouter",
        base_url=base_url,
        model="openrouter/embedding-model",
        api_key="secret-key",
        reasoning_level="none",
    )

    service = LLMService(
        base_url="http://ignored",
        chat_model="chat-model",
        embedding_model="fallback-embedding",
        embedding_dimensions=3,
        provider="ollama",
        model_config_service=config_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResponse({"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    service.client.post = fake_post

    try:
        vector = await service.create_embedding({"entity": "skill", "name": "Python"}, allow_fallback=False)
    finally:
        await service.close()

    assert vector == [0.1, 0.2, 0.3]
    assert captured["url"] == expected_url


@pytest.mark.anyio
async def test_infomaniak_embedding_retries_rate_limit_for_frozen_matching() -> None:
    service = LLMService(
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        chat_model="chat-model",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        provider="openrouter",
    )
    service._matching_frozen = True
    request = httpx.Request(
        "POST",
        "https://api.infomaniak.com/2/ai/114669/openai/v1/embeddings",
    )
    limited = httpx.Response(
        429,
        headers={"Retry-After": "0"},
        json={"error": {"message": "rate limited"}},
        request=request,
    )
    success = httpx.Response(
        200,
        json={"data": [{"embedding": [0.1, 0.2, 0.3]}]},
        request=request,
    )
    service.client.post = AsyncMock(side_effect=[limited, success])

    try:
        vector = await service.create_embedding({"entity": "skill", "name": "Eisenleger"}, allow_fallback=False)
    finally:
        await service.close()

    assert vector == [0.1, 0.2, 0.3]
    assert service.client.post.await_count == 2


@pytest.mark.anyio
async def test_infomaniak_embedding_requests_are_serialized() -> None:
    service = LLMService(
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        chat_model="chat-model",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        provider="openrouter",
    )
    active_requests = 0
    max_active_requests = 0

    async def fake_post(url, headers=None, json=None):
        nonlocal active_requests, max_active_requests
        active_requests += 1
        max_active_requests = max(max_active_requests, active_requests)
        await asyncio.sleep(0.01)
        active_requests -= 1
        return FakeResponse({"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    service.client.post = fake_post
    try:
        await asyncio.gather(*(
            service.create_embedding({"entity": "skill", "name": f"Skill {index}"}, allow_fallback=False)
            for index in range(3)
        ))
    finally:
        await service.close()

    assert max_active_requests == 1


@pytest.mark.parametrize(
    ("payload", "expected_text"),
    [
        (
            {
                "title": "Eisenleger / Armierer",
                "location": "Murten",
                "employment_type": "Temporär",
                "description": "Werbetext " * 1000,
                "required_skills": [{"name": "Baupläne lesen"}],
            },
            "Baupläne lesen",
        ),
        (
            {
                "current_position": "Elektromonteur",
                "location": "Bern",
                "experience": "Berufserfahrung " * 1000,
                "skills": [{"name": "Elektroinstallation"}],
            },
            "Elektroinstallation",
        ),
    ],
)
@pytest.mark.anyio
async def test_create_embedding_compacts_profiles_for_minilm(
    payload: dict[str, object],
    expected_text: str,
) -> None:
    config_service = AsyncMock()
    config_service.get_embedding_model.return_value = ModelRuntimeConfig(
        task="embedding",
        provider="openrouter",
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        model="mini_lm_l12_v2",
        api_key="test-key",
        reasoning_level="none",
    )
    service = LLMService(
        base_url="http://ignored",
        chat_model="chat-model",
        embedding_model="fallback-embedding",
        embedding_dimensions=3,
        model_config_service=config_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        captured["headers"] = headers
        return FakeResponse({"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    service.client.post = fake_post
    try:
        await service.create_embedding(payload, allow_fallback=False)
    finally:
        await service.close()

    embedding_text = captured["json"]["input"]
    assert expected_text in embedding_text
    assert "Werbetext" not in embedding_text
    assert "Berufserfahrung" not in embedding_text
    assert len(embedding_text) <= 255
    assert captured["headers"] == {"Authorization": "Bearer test-key"}
    assert captured["json"]["model"] == "mini_lm_l12_v2"
    assert config_service.get_embedding_model.await_count == 1


@pytest.mark.anyio
async def test_create_embedding_refreshes_stale_config_after_unauthorized() -> None:
    old_config = ModelRuntimeConfig(
        task="embedding",
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        model="openai/text-embedding-3-small",
        api_key=None,
    )
    fresh_config = ModelRuntimeConfig(**{**old_config.__dict__, "api_key": "fresh-secret"})
    config_service = AsyncMock()
    config_service.invalidate = Mock()
    config_service.get_embedding_model.side_effect = [old_config, fresh_config]
    service = LLMService(
        base_url="http://ignored",
        chat_model="chat-model",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        model_config_service=config_service,
    )
    captured_headers: list[dict[str, str]] = []
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/embeddings")
    unauthorized = httpx.Response(
        401,
        json={"error": {"message": "Missing Authentication header"}},
        request=request,
    )

    async def fake_post(url, headers=None, json=None):
        captured_headers.append(headers or {})
        if len(captured_headers) == 1:
            raise httpx.HTTPStatusError("unauthorized", request=request, response=unauthorized)
        return FakeResponse({"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    service.client.post = fake_post

    try:
        vector = await service.create_embedding({"entity": "candidate"}, allow_fallback=False)
    finally:
        await service.close()

    assert vector == [0.1, 0.2, 0.3]
    assert captured_headers == [{}, {"Authorization": "Bearer fresh-secret"}]
    config_service.invalidate.assert_called_once_with("embedding")
    assert config_service.get_embedding_model.await_count == 2


@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1/chat/completions"),
        (
            "https://api.infomaniak.com/2/ai/114669/openai",
            "https://api.infomaniak.com/2/ai/114669/openai/v1/chat/completions",
        ),
    ],
)
@pytest.mark.anyio
async def test_parse_job_description_uses_dynamic_chat_config(base_url: str, expected_url: str) -> None:
    config_service = AsyncMock()
    config_service.get_chat_model.return_value = ModelRuntimeConfig(
        task="chat",
        provider="openrouter",
        base_url=base_url,
        model="openrouter/chat-model",
        api_key="secret-key",
        reasoning_level="none",
    )
    prompt_service = AsyncMock()
    prompt_service.get_prompt.side_effect = lambda key, variables=None: {
        "job_profile_extraction": "Prompt job_profile_extraction",
        "job_profile_extraction_lightweight": "Prompt job_profile_extraction_lightweight",
        "json_only_response_instruction": "Antworte ausschließlich mit gültigem JSON und ohne Markdown oder zusätzlichen Text. Wandle die Eingabe in eine strukturierte JSON-Antwort um.",
    }[key]

    service = LLMService(
        base_url="http://ignored",
        chat_model="fallback-chat",
        embedding_model="fallback-embedding",
        embedding_dimensions=3,
        provider="ollama",
        model_config_service=config_service,
        prompt_service=prompt_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResponse({
            "choices": [
                {
                    "message": {
                        "content": '{"title":"Backend Engineer","company":"Acme","location":"Bern","employment_type":"Vollzeit","department":null,"about_us":"","description":"","requirements":"","benefits":"","required_skills":[],"required_languages":[],"required_degrees":[],"industries":[]}'
                    }
                }
            ]
        })

    service.client.post = fake_post

    try:
        result = await service.parse_job_description("Backend Engineer\nAcme\nBern")
    finally:
        await service.close()

    assert result.title == "Backend Engineer"
    assert captured["url"] == expected_url
    assert captured["headers"] == {"Authorization": "Bearer secret-key"}
    assert captured["json"]["model"] == "openrouter/chat-model"
    assert config_service.get_chat_model.await_count == 1


@pytest.mark.anyio
async def test_chat_request_refreshes_stale_config_after_unauthorized() -> None:
    old_config = ModelRuntimeConfig(
        task="chat",
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        model="openrouter/chat-model",
        api_key=None,
    )
    fresh_config = ModelRuntimeConfig(**{**old_config.__dict__, "api_key": "fresh-secret"})
    config_service = AsyncMock()
    config_service.get_chat_model.side_effect = [old_config, fresh_config]
    config_service.invalidate = Mock()
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Return valid JSON only."
    service = LLMService(
        base_url="http://ignored",
        chat_model="fallback-chat",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        model_config_service=config_service,
        prompt_service=prompt_service,
    )
    captured_headers: list[dict[str, str]] = []
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    unauthorized = httpx.Response(
        401,
        json={"error": {"message": "Missing Authentication header"}},
        request=request,
    )

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured_headers.append(headers or {})
        if len(captured_headers) == 1:
            return unauthorized
        return FakeResponse({"choices": [{"message": {"content": '{"name":"Ada"}'}}]})

    service.client.post = fake_post

    try:
        result = await service._generate_json("Extract name", "Ada Lovelace", required_keys=("name",))
    finally:
        await service.close()

    assert result == {"name": "Ada"}
    assert captured_headers == [{}, {"Authorization": "Bearer fresh-secret"}]
    config_service.invalidate.assert_called_once_with("chat")
    assert config_service.get_chat_model.await_count == 2


@pytest.mark.anyio
async def test_rerank_candidates_uses_a_larger_output_budget_for_complete_json() -> None:
    config_service = AsyncMock()
    config_service.get_chat_model.return_value = ModelRuntimeConfig(
        task="chat",
        provider="openrouter",
        base_url="https://api.infomaniak.com/2/ai/114669/openai",
        model="Qwen/Qwen3.8-27B-FP8",
        api_key="test-key",
        reasoning_level="none",
    )
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Return valid JSON only."
    service = LLMService(
        base_url="http://ignored",
        chat_model="fallback-chat",
        embedding_model="embedding-model",
        embedding_dimensions=3,
        model_config_service=config_service,
        prompt_service=prompt_service,
    )
    captured: dict[str, object] = {}

    async def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return FakeResponse({
            "choices": [{
                "message": {
                    "content": (
                        '{"ranked_candidates":[{"candidate_id":"7","score":80,'
                        '"explanation":"Strong evidence for the role.",'
                        '"strengths":["Relevant experience"],"weaknesses":["Limited detail"]}]}'
                    )
                }
            }]
        })

    service.client.post = fake_post
    try:
        result = await service.rerank_candidates({"title": "Engineer"}, [{"id": "7"}])
    finally:
        await service.close()

    assert result.ranked_candidates[0].candidate_id == "7"
    assert captured["json"]["max_tokens"] == 4096


@pytest.mark.anyio
async def test_llm_service_reports_missing_prompt_resolver() -> None:
    service = LLMService(
        base_url="http://ignored",
        chat_model="fallback-chat",
        embedding_model="fallback-embedding",
        embedding_dimensions=3,
        provider="ollama",
    )

    with pytest.raises(RuntimeError, match="Prompt-Resolver ist nicht konfiguriert"):
        await service._resolve_prompt("candidate_profile_extraction")
