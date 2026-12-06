from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from neo4j import AsyncGraphDatabase

from models import (
    CandidateJobMatch,
    CandidateProfileExtraction,
    JobProfileExtraction,
    JobCandidateMatch,
    MatchingCandidateInput,
    MatchingJobInput,
    Stage1Candidate,
    Stage2Candidate,
)
from services.esco_catalog import normalize_alias
from services.postgres_store import PostgresStore
from services.matching_orchestrator import MatchingOrchestrator, normalize_skill_entries


class Neo4jService:
    def __init__(self, uri: str, user: str, password: str, postgres_store: PostgresStore | None = None) -> None:
        self.driver = AsyncGraphDatabase.driver(
            uri,
            auth=(user, password),
            notifications_min_severity="OFF",
            warn_notification_severity="OFF",
        )
        self.postgres_store = postgres_store

    async def close(self) -> None:
        await self.driver.close()

    async def upsert_esco_concepts(self, concepts: list[dict[str, Any]]) -> None:
        if not concepts:
            return

        normalized_concepts = [
            {
                **concept,
                "normalized_preferred_label": normalize_alias(str(concept["preferred_label"])),
                "normalized_aliases": sorted(
                    {
                        normalize_alias(alias)
                        for alias in concept.get("aliases", [])
                        if isinstance(alias, str) and normalize_alias(alias)
                    }
                ),
            }
            for concept in concepts
        ]
        query = """
        UNWIND $concepts AS concept
        MERGE (canonical:ESCOConcept {uri: concept.uri})
        SET canonical.preferredLabel = concept.preferred_label,
            canonical.normalizedPreferredLabel = concept.normalized_preferred_label,
            canonical.normalizedAliases = concept.normalized_aliases,
            canonical.aliases = coalesce(concept.aliases, []),
            canonical.description = concept.description,
            canonical.release = concept.release
        WITH canonical, concept, [concept.preferred_label] + coalesce(concept.aliases, []) AS labels
        UNWIND labels AS label
        WITH canonical, toLower(trim(label)) AS normalized_label
        WHERE normalized_label <> ''
        MATCH (skill:Skill {name: normalized_label})
        MERGE (skill)-[:CANONICALIZES_TO]->(canonical)
        """
        async with self.driver.session() as session:
            result = await session.run(query, concepts=normalized_concepts)
            await result.consume()

    async def get_esco_concepts_for_aliases(self, aliases: list[str]) -> list[dict[str, Any]]:
        normalized_aliases = sorted({normalize_alias(alias) for alias in aliases if normalize_alias(alias)})
        if not normalized_aliases:
            return []

        query = """
        MATCH (concept:ESCOConcept)
        WHERE concept.normalizedPreferredLabel IN $aliases
           OR any(alias IN coalesce(concept.normalizedAliases, []) WHERE alias IN $aliases)
           OR any(alias IN coalesce(concept.aliases, []) WHERE toLower(trim(alias)) IN $aliases)
        RETURN DISTINCT concept.uri AS uri,
                        concept.preferredLabel AS preferred_label,
                        concept.aliases AS aliases,
                        concept.description AS description,
                        concept.release AS release
        """
        async with self.driver.session() as session:
            result = await session.run(query, aliases=normalized_aliases)
            rows = await result.data()
        return [dict(row) for row in rows]

    async def get_skill_embeddings(
        self,
        skill_names: list[str],
        config_key: str,
    ) -> dict[str, list[float]]:
        if not skill_names:
            return {}
        query = """
        UNWIND $skill_names AS skill_name
        MATCH (s:Skill {name: toLower(skill_name)})
        WHERE s.embedding IS NOT NULL AND s.embeddingConfigKey = $config_key
        RETURN toLower(skill_name) AS name, s.embedding AS embedding
        """
        async with self.driver.session() as session:
            result = await session.run(query, skill_names=skill_names, config_key=config_key)
            rows = await result.data()
        return {
            str(row["name"]): [float(value) for value in row["embedding"]]
            for row in rows
            if row.get("embedding") is not None
        }

    async def store_skill_embeddings(
        self,
        skill_embeddings: dict[str, list[float]],
        config_key: str,
    ) -> None:
        if not skill_embeddings:
            return
        rows = [
            {"name": name, "embedding": embedding}
            for name, embedding in skill_embeddings.items()
        ]
        query = """
        UNWIND $rows AS row
        MERGE (s:Skill {name: toLower(row.name)})
        SET s.embedding = row.embedding,
            s.embeddingConfigKey = $config_key
        """
        async with self.driver.session() as session:
            result = await session.run(query, rows=rows, config_key=config_key)
            await result.consume()

    async def compare_skill_vectors(
        self,
        need_skill_names: list[str],
        candidate_skill_names: list[str],
    ) -> dict[tuple[str, str], float]:
        if not need_skill_names or not candidate_skill_names:
            return {}
        query = """
        UNWIND $need_skill_names AS need_name
        UNWIND $candidate_skill_names AS candidate_name
        MATCH (need:Skill {name: toLower(need_name)})
        MATCH (candidate:Skill {name: toLower(candidate_name)})
        WHERE need.embedding IS NOT NULL AND candidate.embedding IS NOT NULL
          AND size(need.embedding) = size(candidate.embedding)
        WITH need_name, candidate_name,
             need.embedding AS left_vector,
             candidate.embedding AS right_vector
        WITH need_name, candidate_name,
             reduce(dot = 0.0, index IN range(0, size(left_vector) - 1) |
                 dot + left_vector[index] * right_vector[index]
             ) AS dot_product,
             sqrt(reduce(norm = 0.0, value IN left_vector | norm + value * value)) AS left_norm,
             sqrt(reduce(norm = 0.0, value IN right_vector | norm + value * value)) AS right_norm
        WITH need_name, candidate_name,
             CASE
                 WHEN left_norm = 0.0 OR right_norm = 0.0 THEN 0.0
                 ELSE dot_product / (left_norm * right_norm)
             END AS cosine
        RETURN toLower(need_name) AS need_name,
               toLower(candidate_name) AS candidate_name,
               CASE
                   WHEN cosine < 0.0 THEN 0.0
                   WHEN cosine > 1.0 THEN 1.0
                   ELSE cosine
               END AS similarity
        """
        async with self.driver.session() as session:
            result = await session.run(
                query,
                need_skill_names=need_skill_names,
                candidate_skill_names=candidate_skill_names,
            )
            rows = await result.data()
        return {
            (str(row["need_name"]), str(row["candidate_name"])): float(row["similarity"])
            for row in rows
            if row.get("similarity") is not None
        }

    async def delete_candidate(
        self,
        candidate_id: str | None = None,
        *,
        email: str | None = None,
        phone: str | None = None,
        name: str | None = None,
        location: str | None = None,
    ) -> int:
        if candidate_id:
            query = """
            MATCH (c:Candidate {id: $candidate_id})
            DETACH DELETE c
            """
            params = {"candidate_id": candidate_id}
        elif email and email.strip():
            query = """
            MATCH (c:Candidate)
            WHERE toLower(coalesce(c.email, '')) = toLower($email)
            DETACH DELETE c
            """
            params = {"email": email.strip()}
        elif phone and phone.strip():
            query = """
            MATCH (c:Candidate)
            WHERE coalesce(c.phone, '') = $phone
            DETACH DELETE c
            """
            params = {"phone": phone.strip()}
        elif name and name.strip() and location and location.strip():
            query = """
            MATCH (c:Candidate)
            WHERE toLower(coalesce(c.name, '')) = toLower($name)
              AND toLower(coalesce(c.location, '')) = toLower($location)
            WITH collect(c) AS candidates
            WHERE size(candidates) = 1
            UNWIND candidates AS candidate
            DETACH DELETE candidate
            """
            params = {"name": name.strip(), "location": location.strip()}
        else:
            return 0

        async with self.driver.session() as session:
            result = await session.run(query, **params)
            summary = await result.consume()
        return summary.counters.nodes_deleted

    async def upsert_candidate(
        self,
        candidate_id: str,
        profile: CandidateProfileExtraction,
        embedding: list[float],
        skill_embeddings: dict[str, list[float]] | None = None,
        source_hash: str | None = None,
        profile_hash: str | None = None,
        raw_text: str | None = None,
        source: str | None = None,
    ) -> None:
        latest_work = next((item for item in profile.work_history if item.employer or item.position), None)
        latest_education = next((item for item in profile.education_history if item.institution or item.degree), None)
        education_summary = profile.education
        if not education_summary:
            education_summary = latest_education.degree if latest_education and latest_education.degree else None
        if not education_summary and profile.educations:
            education_summary = ", ".join(
                part for part in [profile.educations[0].level, profile.educations[0].field_of_study] if part
            ) or None

        experience_summary = profile.experience
        if not experience_summary and profile.work_history:
            experience_lines = []
            for item in profile.work_history[:3]:
                parts = [part for part in [item.position, item.employer, item.from_date, item.to_date] if part]
                if parts:
                    experience_lines.append(" - ".join([parts[0], ", ".join(parts[1:])]) if len(parts) > 1 else parts[0])
            experience_summary = "\n".join(experience_lines) or None

        query = """
        MERGE (c:Candidate {id: $candidate_id})
        SET c.name = $name,
            c.email = $email,
            c.phone = $phone,
            c.location = $location,
            c.experience_years = $experience_years,
            c.yearsOfExperience = $experience_years,
            c.experience = $experience,
            c.education = $education,
            c.salaryExpectation = $salary_expectation,
            c.desiredSalary = $desired_salary,
            c.availability = $availability,
            c.noticePeriod = $notice_period,
            c.availableFrom = $available_from,
            c.currentEmployer = $current_employer,
            c.currentPosition = $current_position,
            c.nationality = $nationality,
            c.gender = $gender,
            c.linkedinUrl = $linkedin_url,
            c.xingUrl = $xing_url,
            c.githubUrl = $github_url,
            c.portfolioUrl = $portfolio_url,
            c.certificates = $certificates,
            c.driversLicense = $drivers_license,
            c.mobility = $mobility,
            c.tags = $tags,
            c.notes = $notes,
            c.embedding = $embedding
        WITH c
        FOREACH (_ IN CASE WHEN $source_hash IS NULL THEN [] ELSE [1] END |
            SET c.sourceHash = $source_hash
        )
        WITH c
        FOREACH (_ IN CASE WHEN $profile_hash IS NULL THEN [] ELSE [1] END |
            SET c.profileHash = $profile_hash
        )
        WITH c
        UNWIND $skills AS skill
            MERGE (s:Skill {name: toLower(skill.name)})
            SET s.embedding = coalesce($skill_embeddings[toLower(skill.name)], s.embedding)
            SET s.category = skill.category
            MERGE (c)-[hs:HAS_SKILL]->(s)
            SET hs.yearsOfExperience = skill.experience_years,
                hs.level = skill.level
        WITH c
        UNWIND $languages AS lang
            MERGE (l:Language {name: toLower(lang.name)})
            MERGE (c)-[hl:HAS_LANGUAGE]->(l)
            SET hl.level = lang.level
            MERGE (c)-[sp:SPEAKS]->(l)
            SET sp.level = lang.level
        WITH c
        UNWIND $educations AS edu
            MERGE (e:Education {level: edu.level, fieldOfStudy: toLower(edu.field_of_study)})
            MERGE (c)-[:HAS_EDUCATION]->(e)
            MERGE (c)-[:HAS_DEGREE]->(e)
        WITH c
        UNWIND $industries AS industry
            MERGE (i:Industry {name: toLower(industry.name)})
            MERGE (c)-[:HAS_INDUSTRY]->(i)
        WITH c
        UNWIND $work_history AS work
            MERGE (we:WorkExperience {
                candidateId: $candidate_id,
                employer: coalesce(work.employer, ''),
                position: coalesce(work.position, ''),
                fromDate: coalesce(work.from_date, ''),
                toDate: coalesce(work.to_date, ''),
                location: coalesce(work.location, '')
            })
            SET we.isCurrent = coalesce(work.is_current, false),
                we.description = work.description
            MERGE (c)-[:HAS_WORK_HISTORY]->(we)
        WITH c
        UNWIND $education_history AS edu_history
            MERGE (eh:EducationHistory {
                candidateId: $candidate_id,
                institution: coalesce(edu_history.institution, ''),
                degree: coalesce(edu_history.degree, ''),
                fieldOfStudy: coalesce(edu_history.field_of_study, ''),
                fromDate: coalesce(edu_history.from_date, ''),
                toDate: coalesce(edu_history.to_date, '')
            })
            SET eh.description = edu_history.description
            MERGE (c)-[:HAS_EDUCATION_HISTORY]->(eh)
        WITH c
        UNWIND $preferred_roles AS role_name
            MERGE (r:Role {name: toLower(role_name)})
            MERGE (c)-[:PREFERS_ROLE]->(r)
        WITH c
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(s:Skill)
        OPTIONAL MATCH (c)-[:PREFERS_ROLE]->(r:Role)
        FOREACH (_ IN CASE WHEN s IS NULL OR r IS NULL THEN [] ELSE [1] END |
            MERGE (s)-[:BELONGS_TO]->(r)
        )
        """
        async with self.driver.session() as session:
            result = await session.run(
                query,
                candidate_id=candidate_id,
                name=profile.name,
                email=profile.email,
                phone=profile.phone,
                location=profile.location,
                experience_years=profile.experience_years,
                salary_expectation=profile.salary_expectation,
                experience=experience_summary,
                education=education_summary,
                desired_salary=profile.desired_salary,
                availability=profile.availability,
                notice_period=profile.notice_period,
                available_from=profile.availability,
                current_employer=profile.current_employer or (latest_work.employer if latest_work else None),
                current_position=profile.current_position or (latest_work.position if latest_work else None),
                nationality=profile.nationality,
                gender=profile.gender,
                linkedin_url=profile.linkedin_url,
                xing_url=profile.xing_url,
                github_url=profile.github_url,
                portfolio_url=profile.portfolio_url,
                certificates=profile.certificates,
                drivers_license=profile.drivers_license,
                mobility=profile.mobility,
                tags=profile.tags,
                notes=profile.notes,
                embedding=embedding,
                skill_embeddings=skill_embeddings or {},
                source_hash=source_hash,
                profile_hash=profile_hash,
                skills=[item.model_dump() for item in profile.skills],
                languages=[item.model_dump() for item in profile.languages],
                educations=[item.model_dump() for item in profile.educations],
                industries=[item.model_dump() for item in profile.industries],
                work_history=[item.model_dump() for item in profile.work_history],
                education_history=[item.model_dump() for item in profile.education_history],
                preferred_roles=profile.preferred_roles,
            )
            await result.consume()


    async def find_candidate_by_source_hash(self, source_hash: str) -> dict[str, Any] | None:
        query = """
        MATCH (c:Candidate {sourceHash: $source_hash})
        RETURN c.id AS id,
               c.name AS name
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, source_hash=source_hash)
            record = await result.single()
            if not record:
                return None
            return {"id": record["id"], "name": record["name"]}

    async def find_candidate_by_profile_hash(self, profile_hash: str) -> dict[str, Any] | None:
        query = """
        MATCH (c:Candidate {profileHash: $profile_hash})
        RETURN c.id AS id,
               c.name AS name
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, profile_hash=profile_hash)
            record = await result.single()
            if not record:
                return None
            return {"id": record["id"], "name": record["name"]}

    async def find_candidate_by_name(self, candidate_name: str) -> dict[str, Any] | None:
        query = """
        MATCH (c:Candidate)
        WHERE toLower(coalesce(c.name, '')) = toLower($candidate_name)
        RETURN c.id AS id,
               c.name AS name,
               c.location AS location,
               c.experience_years AS experience_years
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, candidate_name=candidate_name)
            record = await result.single()
            if not record:
                return None
            return {
                "id": record["id"],
                "name": record["name"],
                "location": record["location"],
                "experience_years": record["experience_years"],
            }

    async def get_candidate_profile(self, candidate_id: str) -> dict[str, Any] | None:
        query = """
        MATCH (c:Candidate {id: $candidate_id})
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(s:Skill)
        OPTIONAL MATCH (c)-[:HAS_LANGUAGE]->(l:Language)
        OPTIONAL MATCH (c)-[:HAS_EDUCATION]->(e:Education)
        OPTIONAL MATCH (c)-[:PREFERS_ROLE]->(r:Role)
        RETURN c.id AS id,
               c.name AS name,
               c.location AS location,
               c.experience_years AS experience_years,
               c.experience AS experience,
               c.education AS education,
               c.currentEmployer AS current_employer,
               c.currentPosition AS current_position,
               c.salaryExpectation AS salary_expectation,
               c.desiredSalary AS desired_salary,
               c.availability AS availability,
               c.noticePeriod AS notice_period,
               c.availableFrom AS available_from,
               collect(DISTINCT {name: s.name, category: s.category}) AS skills,
               collect(DISTINCT {name: l.name, level: null}) AS languages,
               collect(DISTINCT {level: e.level, field_of_study: e.fieldOfStudy}) AS educations,
               collect(DISTINCT {name: r.name}) AS preferred_roles
        """
        async with self.driver.session() as session:
            result = await session.run(query, candidate_id=candidate_id)
            record = await result.single()
            if not record:
                return None
            return {
                "id": record["id"],
                "name": record["name"],
                "location": record["location"],
                "experience_years": record["experience_years"],
                "experience": record["experience"],
                "education": record["education"],
                "current_employer": record["current_employer"],
                "current_position": record["current_position"],
                "salary_expectation": record["salary_expectation"],
                "desired_salary": record["desired_salary"],
                "availability": record["availability"],
                "notice_period": record["notice_period"],
                "available_from": record["available_from"],
                "skills": [skill for skill in record["skills"] if skill.get("name") is not None],
                "languages": [lang for lang in record["languages"] if lang.get("name") is not None],
                "educations": [edu for edu in record["educations"] if edu.get("field_of_study") is not None],
                "preferred_roles": [role for role in record["preferred_roles"] if role.get("name") is not None],
            }

    async def get_candidate_by_id(self, candidate_id: str) -> dict[str, Any] | None:
        candidate = await self.get_candidate_profile(candidate_id)
        if candidate is None:
            return None
        if self.postgres_store is not None:
            candidate_text = await self.postgres_store.get_candidate_text(candidate_id)
            if candidate_text:
                candidate["raw_text"] = candidate_text.get("original_text") or candidate_text.get("anonymized_text")
                candidate["profile_json"] = candidate_text.get("profile_json")
        return candidate

    async def list_candidates_for_backfill(self) -> list[dict[str, Any]]:
        query = """
        MATCH (c:Candidate)
        CALL {
            WITH c
            OPTIONAL MATCH (c)-[:HAS_WORK_HISTORY]->(we:WorkExperience)
            RETURN collect(DISTINCT CASE WHEN we IS NULL THEN NULL ELSE {
                employer: we.employer,
                position: we.position,
                from_date: we.fromDate,
                to_date: we.toDate,
                is_current: coalesce(we.isCurrent, false),
                description: we.description,
                location: we.location
            } END) AS work_history
        }
        CALL {
            WITH c
            OPTIONAL MATCH (c)-[:HAS_EDUCATION_HISTORY]->(eh:EducationHistory)
            RETURN collect(DISTINCT CASE WHEN eh IS NULL THEN NULL ELSE {
                institution: eh.institution,
                degree: eh.degree,
                field_of_study: eh.fieldOfStudy,
                from_date: eh.fromDate,
                to_date: eh.toDate,
                description: eh.description
            } END) AS education_history
        }
        RETURN c.id AS candidate_id,
               c.name AS name,
               c.email AS email,
               c.phone AS phone,
               c.location AS location,
               c.experience AS experience,
               c.education AS education,
               c.desiredSalary AS desired_salary,
               c.availability AS availability,
               c.languages AS languages,
               c.certificates AS certificates,
               c.driversLicense AS drivers_license,
               c.mobility AS mobility,
               c.notes AS notes,
               c.tags AS tags,
               c.sourceHash AS source_hash,
               c.source AS source,
               c.linkedinUrl AS linkedin_url,
               c.xingUrl AS xing_url,
               c.githubUrl AS github_url,
               c.portfolioUrl AS portfolio_url,
               c.noticePeriod AS notice_period,
               c.nationality AS nationality,
               c.currentEmployer AS current_employer,
               c.currentPosition AS current_position,
               c.gender AS gender,
               work_history,
               education_history
        ORDER BY toLower(coalesce(c.name, '')), c.id
        """
        async with self.driver.session() as session:
            result = await session.run(query)
            rows = await result.data()
        return rows

    async def find_job_by_name(self, job_name: str) -> dict[str, Any] | None:
        query = """
        MATCH (j:Job)
        WHERE toLower(coalesce(j.title, '')) = toLower($job_name)
        RETURN j.id AS id,
               j.title AS title,
               j.company AS company,
               j.department AS department,
               j.location AS location,
               j.employmentType AS employment_type
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, job_name=job_name)
            record = await result.single()
            if not record:
                return None
            return {
                "id": record["id"],
                "title": record["title"],
                "department": record["department"],
                "company": record["company"],
                "location": record["location"],
                "employment_type": record["employment_type"],
            }

    async def get_jobs_for_vectormatch(self, job_ids: Iterable[str], job_titles: Iterable[str] | None = None) -> list[dict[str, Any]]:
        ids = [str(job_id) for job_id in job_ids if str(job_id).strip()]
        titles = [str(title).strip() for title in (job_titles or []) if str(title).strip()]
        if not ids and not titles:
            return []

        query = """
        MATCH (j:Job)
        WHERE toString(j.id) IN $job_ids
           OPTIONAL MATCH (j)-[req:REQUIRES_SKILL|NEED_SKILL]->(s:Skill)
        RETURN j.id AS id,
               j.title AS title,
               j.company AS company,
               j.department AS department,
               j.location AS location,
               j.employmentType AS employment_type,
               [skill IN collect(DISTINCT {name: toLower(s.name), category: coalesce(s.category, 'HardSkill'), priority: coalesce(req.priority, 'Mandatory'), embedding: s.embedding}) WHERE skill.name IS NOT NULL] AS required_skills
        ORDER BY toLower(coalesce(j.title, '')), j.id
        """
        # Mit IDs wird nur per ID gesucht: ein Rueckfall auf den Titel trifft
        # bei gleichnamigen Stellen die falsche (LIMIT 1).
        if ids:
            async with self.driver.session() as session:
                result = await session.run(query, job_ids=ids)
                return await result.data()

        fallback_rows: list[dict[str, Any]] = []
        for title in titles:
            job = await self.find_job_by_name(title)
            if not job:
                continue
            async with self.driver.session() as session:
                result = await session.run(query, job_ids=[str(job["id"])] )
                fallback_rows.extend(await result.data())
        return fallback_rows

    async def get_candidates_for_vectormatch(self, candidate_ids: Iterable[str], candidate_names: Iterable[str] | None = None) -> list[dict[str, Any]]:
        ids = [str(candidate_id) for candidate_id in candidate_ids if str(candidate_id).strip()]
        names = [str(name).strip() for name in (candidate_names or []) if str(name).strip()]
        if not ids and not names:
            return []

        query = """
        MATCH (c:Candidate)
        WHERE toString(c.id) IN $candidate_ids
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(s:Skill)
        OPTIONAL MATCH (c)-[:PREFERS_ROLE]->(r:Role)
        RETURN c.id AS id,
               c.name AS name,
               c.location AS location,
               c.experience AS experience,
               c.experience_years AS experience_years,
               collect(DISTINCT r.name) AS preferred_roles,
             [skill IN collect(DISTINCT {name: toLower(s.name), category: coalesce(s.category, 'HardSkill'), embedding: s.embedding}) WHERE skill.name IS NOT NULL] AS has_skill,
               collect(DISTINCT toLower(s.name)) AS skills
        ORDER BY toLower(coalesce(c.name, '')), c.id
        """
        # Mit IDs wird nur per ID gesucht: ein Rueckfall auf den Namen trifft
        # bei Namensvettern die falsche Person (LIMIT 1).
        if ids:
            async with self.driver.session() as session:
                result = await session.run(query, candidate_ids=ids)
                return await result.data()

        fallback_rows: list[dict[str, Any]] = []
        for name in names:
            candidate = await self.find_candidate_by_name(name)
            if not candidate:
                continue
            async with self.driver.session() as session:
                result = await session.run(query, candidate_ids=[str(candidate["id"])] )
                fallback_rows.extend(await result.data())
        return fallback_rows

    async def get_skill_matching_inputs(
        self,
        *,
        job_ids: Iterable[str] | None = None,
        candidate_ids: Iterable[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        async def ids_for(label: str, selected: Iterable[str] | None) -> list[str]:
            if selected is not None:
                return [str(value) for value in selected]
            async with self.driver.session() as session:
                result = await session.run(f"MATCH (n:{label}) RETURN n.id AS id ORDER BY n.id")
                return [str(row["id"]) for row in await result.data()]

        jobs = await self.get_jobs_for_vectormatch(await ids_for("Job", job_ids))
        candidates = await self.get_candidates_for_vectormatch(await ids_for("Candidate", candidate_ids))
        return jobs, candidates

    async def get_top_job_matches_for_candidate(
        self,
        candidate_id: str,
        limit: int = 10,
        *,
        orchestrator: MatchingOrchestrator,
        model: str,
    ) -> list[CandidateJobMatch]:
        """Deprecated facade: inject MatchingOrchestrator for central persisted skill matching."""
        if limit < 1:
            raise ValueError("Match limit must be positive.")
        rows, jobs, candidates = await self._central_skill_matches(
            candidate_ids=[candidate_id], orchestrator=orchestrator, model=model,
        )
        return [
            CandidateJobMatch(
                job_id=row["jobId"], title=row["jobTitle"],
                **{key: jobs[row["jobId"]].get(key) for key in ("department", "company", "location")},
                **self._skill_match_details(row, jobs[row["jobId"]], candidates[row["candidateId"]]),
            )
            for row in rows[:limit]
        ]

    @staticmethod
    def _skill_match_details(row: dict[str, Any], job: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        covered = [match for match in row["matchedSkills"] if match["covered"]]
        return {
            "method": "vector", "qualified": row["qualified"], "skill_similarity": row["score"] / 100,
            "shared_skills": [match["need_skill"] for match in covered if match["need_skill"].casefold() == (match["has_skill"] or "").casefold()],
            "similar_skills": [match["need_skill"] for match in covered if match["need_skill"].casefold() != (match["has_skill"] or "").casefold()],
            "job_skills": [skill.name for skill in normalize_skill_entries(job.get("required_skills"))],
            "candidate_skills": [skill.name for skill in normalize_skill_entries(
                candidate.get("has_skill") if candidate.get("has_skill") is not None else candidate.get("skills"), required=False,
            )],
        }

    async def _central_skill_matches(
        self, *, orchestrator: MatchingOrchestrator, model: str,
        job_ids: list[str] | None = None, candidate_ids: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        jobs, candidates = await self.get_skill_matching_inputs(job_ids=job_ids, candidate_ids=candidate_ids)
        if (job_ids is not None and not jobs) or (candidate_ids is not None and not candidates):
            raise ValueError("Ausgewaehlte Matching-Entitaet fehlt im Graph.")
        rows, _matched_at = await orchestrator.match_skill_matrix(
            [MatchingJobInput.model_validate(job) for job in jobs],
            [MatchingCandidateInput.model_validate(candidate) for candidate in candidates],
            model=model,
        )
        return rows, {str(job["id"]): job for job in jobs}, {str(candidate["id"]): candidate for candidate in candidates}

    async def _deprecated_top_job_matches_by_overlap(
        self, candidate_id: str, limit: int = 10,
    ) -> list[CandidateJobMatch]:
        """Deprecated reference only; use get_top_job_matches_for_candidate with an orchestrator."""
        query = """
        MATCH (c:Candidate {id: $candidate_id})
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(cs:Skill)
        WITH c,
             collect(DISTINCT toLower(cs.name)) AS candidate_skills,
             [skill IN collect(DISTINCT {name: toLower(cs.name), embedding: cs.embedding})
              WHERE skill.embedding IS NOT NULL] AS candidate_skill_rows
        UNWIND candidate_skill_rows AS candidate_skill
        CALL {
            WITH candidate_skill
            CALL db.index.vector.queryNodes('skill_embeddings_index', $skill_limit, candidate_skill.embedding)
            YIELD node, score
            WHERE node:Skill AND node.name <> candidate_skill.name AND score >= $skill_similarity_threshold
            RETURN collect(DISTINCT toLower(node.name)) AS similar_skill_names
        }
        WITH c,
             candidate_skills,
             collect(DISTINCT similar_skill_names) AS similar_skill_groups
        WITH c,
             candidate_skills,
             reduce(similar_names = [], group IN similar_skill_groups |
                 similar_names + group
             ) AS similar_skill_names
        MATCH (j:Job)
        OPTIONAL MATCH (j)-[:REQUIRES_SKILL]->(js:Skill)
        WITH c,
             candidate_skills,
             similar_skill_names,
             j,
             collect(DISTINCT toLower(js.name)) AS job_skills
        WITH c,
             candidate_skills,
             similar_skill_names,
             j,
             job_skills,
             [skill IN candidate_skills WHERE skill IN job_skills] AS shared_skills,
             [skill IN similar_skill_names WHERE skill IN job_skills] AS similar_skills
        WITH j,
             candidate_skills,
             job_skills,
             shared_skills,
             similar_skills,
             size(shared_skills) AS shared_count,
             size(similar_skills) AS similar_count,
             size(candidate_skills) + size(job_skills) - size(shared_skills) AS union_size
        WHERE size(job_skills) > 0 AND (shared_count > 0 OR similar_count > 0)
        RETURN j.id AS job_id,
               j.title AS title,
               j.department AS department,
               j.company AS company,
               j.location AS location,
               shared_skills AS shared_skills,
               similar_skills AS similar_skills,
               candidate_skills AS candidate_skills,
               job_skills AS job_skills,
               CASE
                   WHEN union_size = 0 THEN 0.0
                   ELSE toFloat(shared_count + (0.6 * similar_count)) / toFloat(union_size)
               END AS skill_similarity
        ORDER BY skill_similarity DESC, shared_count DESC, similar_count DESC, title ASC, job_id ASC
        LIMIT $limit
        """
        async with self.driver.session() as session:
            result = await session.run(
                query,
                candidate_id=candidate_id,
                limit=limit,
                skill_limit=5,
                skill_similarity_threshold=0.80,
            )
            rows = await result.data()

        return [CandidateJobMatch(**row) for row in rows]

    async def get_top_candidate_matches_for_job(
        self,
        job_id: str,
        limit: int = 10,
        *,
        orchestrator: MatchingOrchestrator,
        model: str,
    ) -> list[JobCandidateMatch]:
        """Deprecated facade: inject MatchingOrchestrator for central persisted skill matching."""
        if limit < 1:
            raise ValueError("Match limit must be positive.")
        rows, jobs, candidates = await self._central_skill_matches(
            job_ids=[job_id], orchestrator=orchestrator, model=model,
        )
        return [
            JobCandidateMatch(
                candidate_id=row["candidateId"], name=row["candidateName"],
                **{key: candidates[row["candidateId"]].get(key) for key in ("location", "experience_years")},
                **self._skill_match_details(row, jobs[row["jobId"]], candidates[row["candidateId"]]),
            )
            for row in rows[:limit]
        ]

    async def _deprecated_top_candidates_by_overlap(
        self, job_id: str, limit: int = 10,
    ) -> list[JobCandidateMatch]:
        """Deprecated reference only; use get_top_candidate_matches_for_job with an orchestrator."""
        query = """
        MATCH (j:Job {id: $job_id})
        OPTIONAL MATCH (j)-[:REQUIRES_SKILL]->(js:Skill)
        WITH j,
             collect(DISTINCT toLower(js.name)) AS job_skills,
             [skill IN collect(DISTINCT {name: toLower(js.name), embedding: js.embedding})
              WHERE skill.embedding IS NOT NULL] AS job_skill_rows
        UNWIND job_skill_rows AS job_skill
        CALL {
            WITH job_skill
            CALL db.index.vector.queryNodes('skill_embeddings_index', $skill_limit, job_skill.embedding)
            YIELD node, score
            WHERE node:Skill AND node.name <> job_skill.name AND score >= $skill_similarity_threshold
            RETURN collect(DISTINCT toLower(node.name)) AS similar_skill_names
        }
        WITH j,
             job_skills,
             collect(DISTINCT similar_skill_names) AS similar_skill_groups
        WITH j,
             job_skills,
             reduce(similar_names = [], group IN similar_skill_groups |
                 similar_names + group
             ) AS similar_skill_names
        MATCH (c:Candidate)
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(cs:Skill)
        WITH j,
             job_skills,
             similar_skill_names,
             c,
             collect(DISTINCT toLower(cs.name)) AS candidate_skills
        WITH j,
             job_skills,
             similar_skill_names,
             c,
             candidate_skills,
             [skill IN job_skills WHERE skill IN candidate_skills] AS shared_skills,
             [skill IN similar_skill_names WHERE skill IN candidate_skills] AS similar_skills
        WITH c,
             candidate_skills,
             job_skills,
             shared_skills,
             similar_skills,
             size(shared_skills) AS shared_count,
             size(similar_skills) AS similar_count,
             size(candidate_skills) + size(job_skills) - size(shared_skills) AS union_size
        WHERE size(candidate_skills) > 0 AND (shared_count > 0 OR similar_count > 0)
        RETURN c.id AS candidate_id,
               c.name AS name,
               c.location AS location,
               c.experience_years AS experience_years,
               shared_skills AS shared_skills,
               similar_skills AS similar_skills,
               candidate_skills AS candidate_skills,
               job_skills AS job_skills,
               CASE
                   WHEN union_size = 0 THEN 0.0
                   ELSE toFloat(shared_count + (0.6 * similar_count)) / toFloat(union_size)
               END AS skill_similarity
        ORDER BY skill_similarity DESC, shared_count DESC, similar_count DESC, experience_years DESC, name ASC, candidate_id ASC
        LIMIT $limit
        """
        async with self.driver.session() as session:
            result = await session.run(
                query,
                job_id=job_id,
                limit=limit,
                skill_limit=5,
                skill_similarity_threshold=0.80,
            )
            rows = await result.data()

        return [JobCandidateMatch(**row) for row in rows]

    async def upsert_job(
        self,
        job_id: str,
        profile: JobProfileExtraction,
        embedding: list[float],
        skill_embeddings: dict[str, list[float]] | None = None,
        source_hash: str | None = None,
        profile_hash: str | None = None,
    ) -> None:
        recruiter_company = profile.recruiter_company or None
        employer_company = profile.employer_company or profile.company or None
        query = """
        MERGE (j:Job {id: $job_id})
        SET j.title = $title,
            j.department = $department,
            j.company = $company,
            j.recruiterCompany = $recruiter_company,
            j.employerCompany = $employer_company,
            j.location = $location,
            j.employmentType = $employment_type,
            j.embedding = $embedding
        WITH j
        FOREACH (_ IN CASE WHEN $source_hash IS NULL THEN [] ELSE [1] END |
            SET j.sourceHash = $source_hash
        )
        WITH j
        FOREACH (_ IN CASE WHEN $profile_hash IS NULL THEN [] ELSE [1] END |
            SET j.profileHash = $profile_hash
        )
        WITH j
        FOREACH (_ IN CASE WHEN $recruiter_company IS NULL THEN [] ELSE [1] END |
            MERGE (recruiter:Recruiter {name: toLower($recruiter_company)})
            SET recruiter.displayName = $recruiter_company
            MERGE (j)-[:POSTED_BY]->(recruiter)
        )
        WITH j
        FOREACH (_ IN CASE WHEN $employer_company IS NULL THEN [] ELSE [1] END |
            MERGE (employer:Employer {name: toLower($employer_company)})
            SET employer.displayName = $employer_company
            MERGE (j)-[:FOR_EMPLOYER]->(employer)
        )
        WITH j
        UNWIND $required_skills AS req
            MERGE (s:Skill {name: toLower(req.name)})
            SET s.embedding = coalesce($skill_embeddings[toLower(req.name)], s.embedding)
            SET s.category = req.category
            MERGE (j)-[rs:REQUIRES_SKILL]->(s)
            MERGE (j)-[ns:NEED_SKILL]->(s)
            SET rs.priority = req.priority,
                ns.priority = req.priority,
                rs.jobDescriptionEmbedding = $embedding,
                ns.jobDescriptionEmbedding = $embedding
        WITH j
        UNWIND $required_languages AS lang
            MERGE (l:Language {name: toLower(lang.name)})
            MERGE (j)-[hl:HAS_LANGUAGE]->(l)
            SET hl.level = lang.level
            MERGE (j)-[rl:REQUIRES_LANGUAGE]->(l)
            SET rl.level = lang.level
        WITH j
        UNWIND $required_degrees AS degree
            MERGE (e:Education {level: degree.level, fieldOfStudy: toLower(degree.field_of_study)})
            MERGE (j)-[:HAS_EDUCATION]->(e)
            MERGE (j)-[:REQUIRES_DEGREE]->(e)
        WITH j
        UNWIND $industries AS industry
            MERGE (i:Industry {name: toLower(industry.name)})
            MERGE (j)-[:IN_INDUSTRY]->(i)
        """
        async with self.driver.session() as session:
            result = await session.run(
                query,
                job_id=job_id,
                title=profile.title,
                department=profile.department,
                company=profile.company,
                recruiter_company=recruiter_company,
                employer_company=employer_company,
                location=profile.location,
                employment_type=profile.employment_type,
                embedding=embedding,
                skill_embeddings=skill_embeddings or {},
                source_hash=source_hash,
                profile_hash=profile_hash,
                required_skills=[item.model_dump() for item in profile.required_skills],
                required_languages=[item.model_dump() for item in profile.required_languages],
                required_degrees=[item.model_dump() for item in profile.required_degrees],
                industries=[item.model_dump() for item in profile.industries],
            )
            await result.consume()

    async def find_job_by_source_hash(self, source_hash: str) -> dict[str, Any] | None:
        query = """
        MATCH (j:Job {sourceHash: $source_hash})
        RETURN j.id AS id,
               j.title AS title
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, source_hash=source_hash)
            record = await result.single()
            if not record:
                return None
            return {"id": record["id"], "title": record["title"]}

    async def find_job_by_profile_hash(self, profile_hash: str) -> dict[str, Any] | None:
        query = """
        MATCH (j:Job {profileHash: $profile_hash})
        RETURN j.id AS id,
               j.title AS title
        LIMIT 1
        """
        async with self.driver.session() as session:
            result = await session.run(query, profile_hash=profile_hash)
            record = await result.single()
            if not record:
                return None
            return {"id": record["id"], "title": record["title"]}

    async def get_vectormatch_neo4j_rows(
        self,
        job_ids: Iterable[str],
        candidate_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        """Deprecated reference; load raw skills and call MatchingOrchestrator.match_skill_matrix."""
        normalized_job_ids = [str(job_id) for job_id in job_ids if str(job_id).strip()]
        normalized_candidate_ids = [str(candidate_id) for candidate_id in candidate_ids if str(candidate_id).strip()]
        if not normalized_job_ids or not normalized_candidate_ids:
            return []

        def _best_match_list(category: str | None) -> str:
            """Deprecated Cypher scorer; SkillMatchingService supplies the full pair matrix."""
            if category is None:
                job_filter = "true"
                candidate_filter = "true"
            else:
                category_key = category.strip().lower()
                job_filter = f"toLower(coalesce(jobSkill.category, 'HardSkill')) = '{category_key}'"
                candidate_filter = f"toLower(coalesce(candidateSkill.category, 'HardSkill')) = '{category_key}'"

            return f"""
            [jobSkill IN job_skills WHERE {job_filter} |
                reduce(best = null, candidateSkill IN [skill IN candidate_skills WHERE {candidate_filter.replace('candidateSkill', 'skill')}] |
                    CASE
                        WHEN jobSkill.embedding IS NULL OR candidateSkill.embedding IS NULL THEN best
                        WHEN best IS NULL OR vector.similarity.cosine(jobSkill.embedding, candidateSkill.embedding) > best.similarity THEN
                            {{jobSkill: jobSkill.name, jobSkillCategory: jobSkill.category, candidateSkill: candidateSkill.name, candidateSkillCategory: candidateSkill.category, similarity: vector.similarity.cosine(jobSkill.embedding, candidateSkill.embedding), priority: jobSkill.priority}}
                        ELSE best
                    END
                )
            ]
            """

        def _priority_weight_expression(alias: str) -> str:
            """Deprecated Cypher weights; SkillMatchingService owns priorities and gates."""
            return (
                f"CASE WHEN toLower(replace(replace(coalesce({alias}.priority, 'Mandatory'), '-', '_'), ' ', '_')) = 'mandatory' "
                "THEN 2.0 ELSE 1.0 END"
            )

        query = """
        UNWIND $job_ids AS job_id
           MATCH (j:Job)
           WHERE toString(j.id) = job_id
        OPTIONAL MATCH (j)-[req:REQUIRES_SKILL|NEED_SKILL]->(js:Skill)
        WITH j,
               [skill IN collect(DISTINCT {name: toLower(js.name), category: coalesce(js.category, 'HardSkill'), priority: coalesce(req.priority, 'Mandatory'), embedding: js.embedding})
              WHERE skill.name IS NOT NULL AND skill.embedding IS NOT NULL] AS job_skills
        UNWIND $candidate_ids AS candidate_id
           MATCH (c:Candidate)
           WHERE toString(c.id) = candidate_id
        OPTIONAL MATCH (c)-[hs:HAS_SKILL]->(cs:Skill)
        WITH j,
             job_skills,
             c,
               [skill IN collect(DISTINCT {name: toLower(cs.name), category: coalesce(cs.category, 'HardSkill'), embedding: cs.embedding})
              WHERE skill.name IS NOT NULL AND skill.embedding IS NOT NULL] AS candidate_skills
        WITH j,
             c,
             job_skills,
             candidate_skills,
               __OVERALL_MATCHES__ AS overall_raw_matches,
               __HARD_MATCHES__ AS hard_raw_matches,
               __SOFT_MATCHES__ AS soft_raw_matches
        WITH j,
             c,
             [match IN overall_raw_matches WHERE match IS NOT NULL] AS matched_skills,
             [match IN hard_raw_matches WHERE match IS NOT NULL] AS hard_matches,
             [match IN soft_raw_matches WHERE match IS NOT NULL] AS soft_matches
        WITH j,
             c,
             matched_skills,
             hard_matches,
             soft_matches,
               reduce(totalWeight = 0.0, match IN matched_skills | totalWeight + __OVERALL_WEIGHT__) AS overall_total_weight,
               reduce(weightedSum = 0.0, match IN matched_skills | weightedSum + (__OVERALL_WEIGHT__) * coalesce(match.similarity, 0.0)) AS overall_weighted_sum,
               reduce(totalWeight = 0.0, match IN hard_matches | totalWeight + __HARD_WEIGHT__) AS hard_total_weight,
               reduce(weightedSum = 0.0, match IN hard_matches | weightedSum + (__HARD_WEIGHT__) * coalesce(match.similarity, 0.0)) AS hard_weighted_sum,
               reduce(totalWeight = 0.0, match IN soft_matches | totalWeight + __SOFT_WEIGHT__) AS soft_total_weight,
               reduce(weightedSum = 0.0, match IN soft_matches | weightedSum + (__SOFT_WEIGHT__) * coalesce(match.similarity, 0.0)) AS soft_weighted_sum
        WITH j,
             c,
             matched_skills,
             CASE
                 WHEN overall_total_weight = 0 THEN 0
                 ELSE toInteger(round((overall_weighted_sum / overall_total_weight) * 100))
             END AS raw_score,
             CASE
                 WHEN hard_total_weight = 0 THEN 0
                 ELSE toInteger(round((hard_weighted_sum / hard_total_weight) * 100))
             END AS raw_hard_skill_score,
             CASE
                 WHEN soft_total_weight = 0 THEN 0
                 ELSE toInteger(round((soft_weighted_sum / soft_total_weight) * 100))
             END AS raw_soft_skill_score
        WITH j,
             c,
             matched_skills,
             CASE
                 WHEN raw_score < 0 THEN 0
                 WHEN raw_score > 100 THEN 100
                 ELSE raw_score
             END AS score,
             CASE
                 WHEN raw_hard_skill_score < 0 THEN 0
                 WHEN raw_hard_skill_score > 100 THEN 100
                 ELSE raw_hard_skill_score
             END AS hard_skill_score,
             CASE
                 WHEN raw_soft_skill_score < 0 THEN 0
                 WHEN raw_soft_skill_score > 100 THEN 100
                 ELSE raw_soft_skill_score
             END AS soft_skill_score
        RETURN j.id AS jobId,
               j.title AS jobTitle,
               c.id AS candidateId,
               c.name AS candidateName,
               matched_skills AS matchedSkills,
               score AS score,
               toFloat(score) / 100.0 AS vectorScore,
               toFloat(hard_skill_score) / 100.0 AS hardSkillScore,
               toFloat(soft_skill_score) / 100.0 AS softSkillScore
        ORDER BY jobTitle ASC, candidateName ASC
        """
        query = query.replace("__OVERALL_MATCHES__", _best_match_list(None))
        query = query.replace("__HARD_MATCHES__", _best_match_list("HardSkill"))
        query = query.replace("__SOFT_MATCHES__", _best_match_list("SoftSkill"))
        query = query.replace("__OVERALL_WEIGHT__", _priority_weight_expression("match"))
        query = query.replace("__HARD_WEIGHT__", _priority_weight_expression("match"))
        query = query.replace("__SOFT_WEIGHT__", _priority_weight_expression("match"))
        async with self.driver.session() as session:
            result = await session.run(
                query,
                job_ids=normalized_job_ids,
                candidate_ids=normalized_candidate_ids,
            )
            rows = await result.data()

        rows.sort(key=lambda item: item["score"], reverse=True)
        return rows

    async def get_job_profile(self, job_id: str) -> dict[str, Any] | None:
        query = """
        MATCH (j:Job {id: $job_id})
        OPTIONAL MATCH (j)-[req:REQUIRES_SKILL|NEED_SKILL]->(s:Skill)
         OPTIONAL MATCH (j)-[rql:REQUIRES_LANGUAGE|HAS_LANGUAGE]->(l:Language)
         OPTIONAL MATCH (j)-[:REQUIRES_DEGREE|HAS_EDUCATION]->(d:Education)
         OPTIONAL MATCH (j)-[:IN_INDUSTRY]->(i:Industry)
        RETURN j.id AS id,
               j.title AS title,
               j.department AS department,
             j.company AS company,
               j.location AS location,
             j.employmentType AS employment_type,
               j.embedding AS embedding,
             collect(DISTINCT {name: s.name, category: s.category, priority: req.priority}) AS required_skills,
             collect(DISTINCT {name: l.name, level: rql.level}) AS required_languages,
             collect(DISTINCT {level: d.level, field_of_study: d.fieldOfStudy}) AS required_degrees,
             collect(DISTINCT {name: i.name}) AS industries
        """
        async with self.driver.session() as session:
            result = await session.run(query, job_id=job_id)
            record = await result.single()
            if not record:
                return None
            return {
                "id": record["id"],
                "title": record["title"],
                "department": record["department"],
                "company": record["company"],
                "location": record["location"],
                "employment_type": record["employment_type"],
                "embedding": record["embedding"],
                "required_skills": [
                    skill
                    for skill in record["required_skills"]
                    if skill.get("name") is not None
                ],
                "required_languages": [
                    lang
                    for lang in record["required_languages"]
                    if lang.get("name") is not None
                ],
                "required_degrees": [
                    degree
                    for degree in record["required_degrees"]
                    if degree.get("field_of_study") is not None
                ],
                "industries": [
                    industry
                    for industry in record["industries"]
                    if industry.get("name") is not None
                ],
            }

    async def delete_job(
        self,
        job_id: str | None = None,
        *,
        title: str | None = None,
        company: str | None = None,
        location: str | None = None,
        employment_type: str | None = None,
    ) -> int:
        if job_id:
            query = """
            MATCH (j:Job {id: $job_id})
            DETACH DELETE j
            """
            async with self.driver.session() as session:
                result = await session.run(query, job_id=job_id)
                summary = await result.consume()
            return summary.counters.nodes_deleted

        conditions = []
        params: dict[str, str] = {}

        def add_condition(field: str, value: str | None) -> None:
            if value is None or not str(value).strip():
                return
            params[field] = str(value).strip()
            conditions.append(f"toLower(coalesce(j.{field}, '')) = toLower(${field})")

        add_condition("title", title)
        add_condition("company", company)
        add_condition("location", location)
        add_condition("employment_type", employment_type)

        if not conditions:
            return 0

        query = f"""
        MATCH (j:Job)
        WHERE {' AND '.join(conditions)}
        DETACH DELETE j
        """
        async with self.driver.session() as session:
            result = await session.run(query, **params)
            summary = await result.consume()
        return summary.counters.nodes_deleted

    async def stage1_filter_candidates(
        self,
        job_id: str,
        limit: int = 100,
    ) -> list[Stage1Candidate]:
        """Deprecated prefilter; get_skill_matching_inputs loads candidates without skill filtering."""
        query = """
        MATCH (j:Job {id: $job_id})
        OPTIONAL MATCH (j)-[req:REQUIRES_SKILL]->(ms:Skill)
        WHERE toLower(coalesce(req.priority, '')) = 'mandatory'
        WITH j, collect(DISTINCT toLower(ms.name)) AS mandatory_skills
        MATCH (c:Candidate)
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(cs:Skill)
        WITH j, mandatory_skills, c, collect(DISTINCT toLower(cs.name)) AS candidate_skills
        OPTIONAL MATCH (c)-[:PREFERS_ROLE]->(pr:Role)<-[:BELONGS_TO]-(:Skill)<-[:REQUIRES_SKILL]-(j)
        WITH j, mandatory_skills, c, candidate_skills, count(DISTINCT pr) AS role_overlap
        WITH c,
             role_overlap,
             mandatory_skills,
             size([s IN candidate_skills WHERE s IN mandatory_skills]) AS mandatory_overlap,
             toLower(coalesce(c.location, '')) = toLower(coalesce(j.location, '')) AS location_match
        WHERE mandatory_overlap > 0 OR role_overlap > 0 OR location_match
        RETURN c.id AS id,
               mandatory_overlap AS mandatory_overlap,
               role_overlap AS role_overlap,
               location_match AS location_match
        ORDER BY mandatory_overlap DESC, role_overlap DESC, location_match DESC, coalesce(c.experience_years, 0) DESC
        LIMIT $limit
        """
        async with self.driver.session() as session:
            result = await session.run(query, job_id=job_id, limit=limit)
            rows = await result.data()
        return [Stage1Candidate(**row) for row in rows]

    async def stage2_rank_candidates(
        self,
        job_profile: dict[str, Any],
        candidate_ids: Iterable[str],
        limit: int = 10,
    ) -> list[Stage2Candidate]:
        """Deprecated hybrid ranking; use MatchingOrchestrator.match_skill_matrix before Top-N."""
        candidate_ids = list(candidate_ids)
        if not candidate_ids:
            return []

        job_skills = sorted({skill["name"].lower() for skill in job_profile["required_skills"]})
        job_embedding = job_profile["embedding"]

        vector_query = """
        CALL db.index.vector.queryNodes('candidate_embedding_index', $k, $job_embedding)
        YIELD node, score
        WHERE node:Candidate AND node.id IN $candidate_ids
        RETURN node.id AS id, score
        ORDER BY score DESC
        """

        detail_query = """
        MATCH (c:Candidate)
        WHERE c.id IN $candidate_ids
        OPTIONAL MATCH (c)-[:HAS_SKILL]->(s:Skill)
        OPTIONAL MATCH (c)-[:PREFERS_ROLE]->(r:Role)
        RETURN c.id AS id,
               c.name AS name,
               c.location AS location,
               c.experience_years AS experience_years,
               collect(DISTINCT toLower(s.name)) AS skills,
               collect(DISTINCT r.name) AS preferred_roles
        """

        async with self.driver.session() as session:
            vector_results = await session.run(
                vector_query,
                k=max(limit * 10, 100),
                job_embedding=job_embedding,
                candidate_ids=candidate_ids,
            )
            vector_rows = await vector_results.data()
            ordered_ids = [row["id"] for row in vector_rows]
            scores_by_id = {row["id"]: float(row["score"]) for row in vector_rows}

            if not ordered_ids:
                return []

            detail_results = await session.run(detail_query, candidate_ids=ordered_ids)
            detail_rows = await detail_results.data()

        details_by_id = {row["id"]: row for row in detail_rows}
        ranked: list[Stage2Candidate] = []

        for candidate_id in ordered_ids:
            detail = details_by_id.get(candidate_id)
            if not detail:
                continue
            skills = [skill for skill in detail["skills"] if skill]
            jaccard = self._jaccard_similarity(job_skills, skills)
            vector_score = scores_by_id[candidate_id]
            combined_score = (vector_score + jaccard) / 2
            ranked.append(
                Stage2Candidate(
                    id=candidate_id,
                    name=detail.get("name"),
                    location=detail.get("location"),
                    experience_years=detail.get("experience_years"),
                    skills=skills,
                    preferred_roles=[role for role in detail.get("preferred_roles", []) if role],
                    vector_score=vector_score,
                    jaccard_score=jaccard,
                    combined_score=combined_score,
                )
            )

        ranked.sort(key=lambda item: item.combined_score, reverse=True)
        return ranked[:limit]

    @staticmethod
    def _jaccard_similarity(a: list[str], b: list[str]) -> float:
        """Deprecated reference; use directed coverage from SkillMatchingService."""
        left = set(a)
        right = set(b)
        union = left | right
        if not union:
            return 0.0
        return float(len(left & right) / len(union))

    @staticmethod
    def _score_from_matched_skills(matched_skills: list[dict[str, Any]], category: str | None = None) -> int:
        """Deprecated regression reference; use SkillMatchingService category assessments."""
        relevant = [
            pair
            for pair in matched_skills
            if category is None or (
                pair.get("jobSkillCategory") == category and pair.get("candidateSkillCategory") == category
            )
        ]
        if not relevant:
            return 0
        total_similarity = sum(float(pair.get("similarity") or 0.0) for pair in relevant)
        return max(0, min(100, round((total_similarity / len(relevant)) * 100)))
