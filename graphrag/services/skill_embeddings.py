from __future__ import annotations

import asyncio
from collections.abc import Sequence
from math import isfinite
from typing import Any, Protocol


class SkillEmbeddingProvider(Protocol):
    async def create_embedding(
        self,
        payload: dict[str, Any],
        *,
        allow_fallback: bool = True,
    ) -> list[float]: ...

class SkillEmbeddingStore(Protocol):
    async def get_skill_embeddings(
        self,
        skill_names: list[str],
        config_key: str,
    ) -> dict[str, list[float]]: ...

    async def store_skill_embeddings(
        self,
        skill_embeddings: dict[str, list[float]],
        config_key: str,
    ) -> None: ...


async def get_or_create_skill_embeddings(
    skill_names: Sequence[str],
    llm_service: SkillEmbeddingProvider,
    db_service: SkillEmbeddingStore,
) -> dict[str, list[float]]:
    names_by_key: dict[str, str] = {}
    for name in skill_names:
        if isinstance(name, str) and name.strip():
            cleaned = name.strip()
            names_by_key.setdefault(cleaned.lower(), cleaned)
    if not names_by_key:
        return {}

    get_cache_key = getattr(llm_service, "get_embedding_cache_key", None)
    if callable(get_cache_key):
        config_key = await get_cache_key()
    else:
        config_key = f"test-provider:{type(llm_service).__module__}.{type(llm_service).__qualname__}"
    embeddings = await db_service.get_skill_embeddings(list(names_by_key), config_key)
    _validate_dimensions(embeddings, {})
    missing = [key for key in names_by_key if key not in embeddings]
    if missing:
        vectors = await asyncio.gather(
            *(
                llm_service.create_embedding(
                    {"entity": "skill", "name": names_by_key[key]},
                    allow_fallback=False,
                )
                for key in missing
            )
        )
        created = {
            key: _validated_embedding(vector)
            for key, vector in zip(missing, vectors)
        }
        _validate_dimensions(embeddings, created)
        await db_service.store_skill_embeddings(created, config_key)
        embeddings.update(created)

    _validate_dimensions(embeddings, {})
    return {
        key: _validated_embedding(embeddings[key])
        for key in names_by_key
    }


def _validated_embedding(vector: Sequence[float]) -> list[float]:
    values = [float(value) for value in vector]
    if not values or any(not isfinite(value) for value in values):
        raise ValueError("Skill-Embeddings müssen endliche numerische Werte enthalten.")
    return values


def _validate_dimensions(
    existing: dict[str, list[float]],
    created: dict[str, list[float]],
) -> None:
    dimensions = {len(vector) for vector in (*existing.values(), *created.values())}
    if len(dimensions) > 1:
        raise ValueError("Skill-Embeddings desselben Modells müssen dieselbe Dimension haben.")
