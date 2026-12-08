from __future__ import annotations

from unittest.mock import AsyncMock

from services.llm import LLMService


import pytest


def test_candidate_name_unreliable_detection() -> None:
    assert LLMService._is_unreliable_candidate_name("Unknown Candidate") is True
    assert LLMService._is_unreliable_candidate_name("CV Profile") is True
    assert LLMService._is_unreliable_candidate_name("Senior .NET Core Developer") is True
    assert LLMService._is_unreliable_candidate_name("Anna Mueller") is False


@pytest.mark.parametrize(
    "value",
    [
        "Senior .NET Core Developer",
        "Junior Software Engineer",
        "Projektleiter Digitalisierung",
        "Werkstudent Data Science",
        "Principal Consultant",
        "Unknown Candidate",
        "n/a",
        "anna@example.com",
        "Bewerber 42",
    ],
)
def test_job_titles_and_placeholders_are_rejected(value: str) -> None:
    assert LLMService._is_unreliable_candidate_name(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "Anna Mueller",
        # Diese Nachnamen sind zugleich Berufsbezeichnungen und im deutschen
        # Sprachraum sehr haeufig - sie duerfen keinesfalls anschlagen.
        "Thomas Koch",
        "Anna Schneider",
        "Peter Bauer",
        "Maria Weber",
        "Stefan Fischer",
        "Julia Richter",
        "Michael Schaefer",
        "Sabine Jaeger",
        "Klaus Wagner",
        "Jean-Luc Picard",
        "Maria del Carmen Garcia Lopez",
    ],
)
def test_real_names_are_accepted(value: str) -> None:
    assert LLMService._is_unreliable_candidate_name(value) is False


def test_infer_candidate_name_from_text() -> None:
    raw_text = """
    Anna Mueller
    Senior Data Engineer
    Berlin, Germany
    anna.mueller@example.com
    """
    assert LLMService._infer_candidate_name_from_text(raw_text) == "Anna Mueller"


@pytest.mark.anyio
async def test_parse_candidate_cv_uses_one_profile_extraction_for_candidate_name() -> None:
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "Identify the CV owner, not contacts or references."
    service = LLMService(
        base_url="http://fake-ai",
        chat_model="test-model",
        embedding_model="test-embedding",
        embedding_dimensions=8,
        prompt_service=prompt_service,
    )
    raw_text = "Lebenslauf\nAnna Mueller\nReferenz: Peter Bauer\nBerufserfahrung: ..."
    extraction_calls: list[str] = []

    async def fake_generate_json(**kwargs):
        extraction_calls.append(kwargs["user_content"])
        assert kwargs["num_predict"] == 3200
        assert kwargs["system_prompt"] == "Identify the CV owner, not contacts or references."
        return {"name": "Anna Mueller"}

    service._generate_json = fake_generate_json  # type: ignore[method-assign]

    try:
        profile = await service.parse_candidate_cv(raw_text)
    finally:
        await service.close()

    assert profile.name == "Anna Mueller"
    assert extraction_calls == [raw_text]
    prompt_service.get_prompt.assert_awaited_once_with("candidate_profile_extraction")


@pytest.mark.anyio
async def test_parse_candidate_cv_uses_text_fallback_for_unreliable_model_name() -> None:
    prompt_service = AsyncMock()
    prompt_service.get_prompt.return_value = "test prompt"
    service = LLMService(
        base_url="http://fake-ai",
        chat_model="test-model",
        embedding_model="test-embedding",
        embedding_dimensions=8,
        prompt_service=prompt_service,
    )

    async def fake_generate_json(**kwargs):
        assert kwargs["num_predict"] == 3200
        return {"name": "Senior Data Engineer"}

    service._generate_json = fake_generate_json  # type: ignore[method-assign]

    try:
        profile = await service.parse_candidate_cv(
            "Anna Mueller\nSenior Data Engineer\nBerufserfahrung: ..."
        )
    finally:
        await service.close()

    assert profile.name == "Anna Mueller"
    prompt_service.get_prompt.assert_awaited_once_with("candidate_profile_extraction")


def test_normalize_candidate_skills_accepts_string_and_string_items() -> None:
    skills = LLMService._normalize_candidate_skills("Python, SQL; Docker")
    assert [skill["name"] for skill in skills] == ["Python", "SQL", "Docker"]

    skills = LLMService._normalize_candidate_skills(["Python", {"skill_name": "SQL"}, "python"])
    assert [skill["name"] for skill in skills] == ["Python", "SQL"]
