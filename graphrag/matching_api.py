from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
import re
from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
import httpx
import psycopg

from config import settings
from batch_api import public_matching_error
from plugins.billing.service import BillingService
from models import (
	MatchingCandidateInput,
	MatchingJobInput,
	MatchingMatrixPayload,
	MatchingMatrixRequest,
	KiMatchPairFailure,
	KiMatchPairInput,
	KiMatchPairResult,
	KiMatchPairsRequest,
	KiMatchPairsResponse,
	MatchingResultItem,
	MatchingResultsPayload,
	MatchingRunRequest,
	MatchingRunStatusResponse,
	SkillMatchingRequest,
	SkillMatchingResponse,
	SkillMatchItem,
	SkillMissingItem,
	VectorMatchPayload,
	VectorMatchRequest,
	VectorMatchRow,
	VectorMatchNeo4jPayload,
	SelectedSkillRequest,
	SelectedSkillResponse,
)
from services.skill_matching import RequiredSkill, SkillMatchingService
from services.matching_orchestrator import MatchingOrchestrator
from services.matching_cache import MatchingEvaluationError, MatchingLeaseLostError, MatchingPendingError
from services.matching_pipeline import MatchingRequestCoordinator

SKILL_MATCHING_API_METHOD = "POST"
SKILL_MATCHING_API_PATH = "/match/skills"
UNCERTAIN_PROVIDER_RESULT_MESSAGE = (
	"Der KI-Anbieteraufruf wurde gestartet, aber es wurde kein Ergebnis gespeichert. "
	"Die Paarung wurde deshalb nicht automatisch wiederholt. Öffne Admin > Batchverarbeitung, "
	"wähle den Lauf und die Paarung aus und bestätige den erneuten Versuch. Dabei kann ein weiterer "
	"Anbieteraufruf Kosten verursachen."
)


def public_ai_matching_error(error: Exception) -> str:
	if isinstance(error, MatchingEvaluationError) and error.status == 'needs_review':
		return UNCERTAIN_PROVIDER_RESULT_MESSAGE
	return str(error)


def create_matching_router(llm_service=None, db_service=None, *, matching_requests=None) -> APIRouter:
	router = APIRouter()
	billing_store = getattr(db_service, 'postgres_store', None) or getattr(llm_service, 'postgres_store', None)
	billing_service = BillingService(billing_store) if billing_store is not None else None
	requests = matching_requests or MatchingRequestCoordinator(billing_store)

	@router.get('/matching/runs/{run_id}', response_model=MatchingRunStatusResponse)
	async def matching_run_status(run_id: UUID, request: Request):
		if billing_store is None or billing_service is None:
			raise HTTPException(status_code=503, detail='Matching services are not available')
		actor = await billing_service.actor_for_request(request)
		run = await billing_store.get_matching_run(str(run_id))
		if run is None or (run['actor_user_id'] != actor.user_id and actor.role != 'admin'):
			raise HTTPException(status_code=404, detail='Matching run not found')
		pending = await billing_store.get_matching_pending_response(str(run_id))
		progress = await billing_store.get_matching_run_progress(str(run_id))
		return MatchingRunStatusResponse(
			**pending, method=run['method'], stage=run['stage'], targetCount=run['target_count'],
			updatedAt=progress['updatedAt'], errorCode=public_matching_error(run['error_code']),
			resultPayload=run['result_payload'], counters=progress,
		)

	skill_matching_service = (
		SkillMatchingService(
			llm_service,
			db_service,
			similarity_cutoff=settings.skill_matching_cutoff,
		)
		if llm_service is not None and db_service is not None
		else None
	)
	orchestrator = (
		MatchingOrchestrator(skill_matching_service, postgres_store=billing_store, llm_service=llm_service)
		if skill_matching_service is not None else None
	)

	async def central_skill_matrix(jobs, candidates, request: Request, engine='python'):
		if orchestrator is None:
			raise HTTPException(status_code=503, detail='Skill matching services are not available')
		try:
			return await orchestrator.match_skill_matrix(
				jobs, candidates, model=settings.resolved_embedding_model, engine=engine,
				run_id=request.state.matching_run_id, on_plan=request.state.matching_on_plan,
			)
		except MatchingPendingError:
			raise
		except MatchingLeaseLostError:
			raise
		except ValueError as error:
			raise HTTPException(status_code=422, detail=str(error)) from error
		except (RuntimeError, psycopg.Error, httpx.HTTPError) as error:
			logging.getLogger(__name__).exception('Skill-Matching oder Paarpersistenz fehlgeschlagen')
			raise HTTPException(status_code=503, detail=str(error)) from error

	async def resolve_graph_ids(table: str, requested: list[Any]) -> dict[str, str]:
		"""Angefragte ID -> ID des Neo4j-Knotens. PostgreSQL-IDs (Zahlen) werden
		in die UUID des Datensatzes uebersetzt, UUIDs bleiben unveraendert. So
		findet das Matching Bewerber und Stellen per ID statt ueber den Namen."""
		values = list(dict.fromkeys(str(value).strip() for value in requested if str(value).strip()))
		mapping: dict[str, str] = {}
		if billing_store is not None and any(value.isdigit() for value in values):
			mapping = await billing_store.graph_ids_for(table, values)
		return {value: mapping.get(value, value) for value in values}

	def missing_ids(graph_ids: dict[str, str], found_rows: list[dict[str, Any]]) -> list[str]:
		found = {str(row.get('id')) for row in found_rows if row.get('id') is not None}
		return [requested for requested, graph_id in graph_ids.items() if graph_id not in found]

	async def load_vectormatch_inputs(payload: VectorMatchRequest) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str]]:
		job_graph_ids = await resolve_graph_ids('jobs', payload.job_ids)
		candidate_graph_ids = await resolve_graph_ids('candidates', payload.cv_ids)
		jobs_raw = await db_service.get_jobs_for_vectormatch(list(job_graph_ids.values()), payload.job_titles)
		candidates_raw = await db_service.get_candidates_for_vectormatch(list(candidate_graph_ids.values()), payload.candidate_names)
		missing_jobs = missing_ids(job_graph_ids, jobs_raw)
		missing_candidates = missing_ids(candidate_graph_ids, candidates_raw)
		# Nie still ein leeres Ergebnis: fehlt alles auf einer Seite, sagt die
		# Antwort genau, welche IDs in Neo4j fehlen.
		if not jobs_raw:
			raise HTTPException(status_code=404, detail={
				'error': 'Keine der angegebenen Stellen ist in Neo4j vorhanden',
				'missingJobIds': missing_jobs,
				'missingCandidateIds': missing_candidates,
			})
		if not candidates_raw:
			raise HTTPException(status_code=404, detail={
				'error': 'Keiner der angegebenen Bewerber ist in Neo4j vorhanden',
				'missingJobIds': missing_jobs,
				'missingCandidateIds': missing_candidates,
			})
		return jobs_raw, candidates_raw, missing_jobs, missing_candidates

	field_profiles = [
		('skills', 'skills', 'Fachliche Qualifikation / Skills', 34),
		('experience', 'experience', 'Berufserfahrung', 14),
		('education', 'education', 'Ausbildung / Hochschulabschluss', 10),
		('languages', 'languages', 'Sprachkenntnisse', 8),
		('location', 'location', 'Wohnortnähe / Standort', 12),
		('certificates', 'certificates', 'Zertifikate / Weiterbildungen', 5),
		('mobility', 'mobility', 'Mobilität / Führerschein', 4),
		('availability', 'availability', 'Verfügbarkeit / Startdatum', 3),
		('salary', 'desired_salary', 'Gehaltsvorstellung', 2),
		('cultural_fit', None, 'Kulturelle Passung / Soft Skills', 8),
	]

	def normalize_text(value: Any) -> str:
		if value is None:
			return ''
		if isinstance(value, str):
			return value.strip()
		if isinstance(value, (int, float, bool)):
			return str(value).strip()
		if isinstance(value, dict):
			parts = []
			for key in ('name', 'label', 'title', 'value', 'skill', 'degree', 'field_of_study', 'institution'):
				item = value.get(key)
				if item is not None:
					parts.append(normalize_text(item))
			return ' '.join(part for part in parts if part)
		if isinstance(value, list):
			parts = [normalize_text(item) for item in value]
			return ' '.join(part for part in parts if part)
		return str(value).strip()

	def normalize_skill_category(value: Any) -> str | None:
		category = normalize_text(value)
		if category in {'HardSkill', 'SoftSkill'}:
			return category
		return None

	def extract_terms(value: Any) -> set[str]:
		text = normalize_text(value).lower()
		if not text:
			return set()
		terms = set(re.split(r'[^\w#+.-]+', text))
		return {term for term in terms if term}

	def build_job_terms(job: MatchingJobInput) -> set[str]:
		terms = set()
		for value in (job.title, job.description, job.requirements, job.location, job.type):
			terms |= extract_terms(value)
		return terms

	def build_candidate_terms(candidate: MatchingCandidateInput) -> set[str]:
		terms = set()
		for value in (
			candidate.name,
			candidate.location,
			candidate.experience,
			candidate.skills,
			candidate.education,
			candidate.desired_salary,
			candidate.availability,
			candidate.languages,
			candidate.certificates,
			candidate.mobility,
		):
			terms |= extract_terms(value)
		return terms

	def build_candidate_general_terms(candidate: MatchingCandidateInput) -> set[str]:
		terms = build_candidate_terms(candidate)
		terms -= extract_terms(candidate.location)
		return terms

	def weight_factor(base_weight: int, weight_override: int | None) -> float:
		adjustment = (weight_override or 0) / 12.0
		return max(0.25, 1.0 + adjustment) * base_weight

	def overlap_score(job_value: Any, candidate_value: Any) -> tuple[float, list[str]]:
		"""Deprecated reference; skill coverage uses MatchingOrchestrator, never overlap."""
		job_terms = extract_terms(job_value)
		candidate_terms = extract_terms(candidate_value)
		if not job_terms or not candidate_terms:
			return 0.0, []
		shared = sorted(job_terms & candidate_terms)
		if not shared:
			return 0.0, []
		coverage = len(shared) / max(1, min(len(candidate_terms), 5))
		return min(1.0, coverage), shared

	def location_score(job: MatchingJobInput, candidate: MatchingCandidateInput) -> tuple[float, list[str]]:
		job_location = normalize_text(job.location).lower()
		candidate_location = normalize_text(candidate.location).lower()
		if not job_location or not candidate_location:
			return 0.0, []
		if job_location == candidate_location:
			return 1.0, [job_location]
		job_terms = extract_terms(job.location)
		candidate_terms = extract_terms(candidate.location)
		shared = sorted(job_terms & candidate_terms)
		if shared:
			return 0.7, shared
		if job_location in candidate_location or candidate_location in job_location:
			return 0.6, [job_location, candidate_location]
		return 0.0, []

	def general_fit_score(job_terms: set[str], candidate_terms: set[str]) -> tuple[float, list[str]]:
		shared = sorted(job_terms & candidate_terms)
		if not shared:
			return 0.0, []
		coverage = len(shared) / max(1, min(len(candidate_terms), 6))
		return min(1.0, coverage), shared

	def build_job_text_terms(job: MatchingJobInput) -> set[str]:
		terms = set()
		for value in (job.title, job.description, job.requirements, job.location, job.type):
			terms |= extract_terms(value)
		return terms

	def job_terms_for(field_key: str, job: MatchingJobInput) -> set[str]:
		base_terms = set()
		for value in (job.title, job.description, job.requirements):
			base_terms |= extract_terms(value)
		if field_key == 'location':
			return extract_terms(job.location)
		if field_key in {'availability', 'salary'}:
			return base_terms | extract_terms(job.type)
		return base_terms

	def normalize_skill_entries(value: Any, default_priority: str = 'Mandatory') -> list[dict[str, Any]]:
		"""Deprecated reference; use matching_orchestrator.normalize_skill_entries."""
		if value is None:
			return []

		items: list[Any]
		if isinstance(value, dict):
			items = [value]
		elif isinstance(value, str):
			items = [part.strip() for part in re.split(r'[,;\n|]+', value) if part.strip()]
		elif isinstance(value, list):
			items = value
		else:
			items = [value]

		normalized: list[dict[str, Any]] = []
		seen: set[str] = set()
		for item in items:
			if isinstance(item, dict):
				name = normalize_text(item.get('name') or item.get('label') or item.get('title') or item.get('skill') or item.get('value'))
				priority = normalize_text(item.get('priority') or item.get('importance') or default_priority) or default_priority
			else:
				name = normalize_text(item)
				priority = default_priority
			if not name:
				continue
			key = name.lower()
			if key in seen:
				continue
			seen.add(key)
			normalized.append({'name': name, 'priority': priority})
		return normalized

	def normalize_vector_skill_entries(value: Any, default_priority: str = 'Mandatory', default_category: str = 'HardSkill') -> list[dict[str, Any]]:
		"""Deprecated reference; central normalization preserves priorities and categories."""
		if value is None:
			return []

		items: list[Any]
		if isinstance(value, dict):
			items = [value]
		elif isinstance(value, str):
			items = [part.strip() for part in re.split(r'[,;\n|]+', value) if part.strip()]
		elif isinstance(value, list):
			items = value
		else:
			items = [value]

		normalized: list[dict[str, Any]] = []
		seen: set[str] = set()
		for item in items:
			if isinstance(item, dict):
				name = normalize_text(item.get('name') or item.get('label') or item.get('title') or item.get('skill') or item.get('value'))
				priority = normalize_text(item.get('priority') or item.get('importance') or default_priority) or default_priority
				category = normalize_skill_category(item.get('category')) or default_category
				embedding = item.get('embedding')
			else:
				name = normalize_text(item)
				priority = default_priority
				category = default_category
				embedding = None
			if not name:
				continue
			key = name.lower()
			if key in seen:
				continue
			seen.add(key)
			entry: dict[str, Any] = {'name': name, 'priority': priority, 'category': category}
			if embedding is not None:
				entry['embedding'] = embedding
			normalized.append(entry)
		return normalized

	def get_required_skills(job: MatchingJobInput) -> list[dict[str, Any]]:
		"""Deprecated text fallback; productive matching requires prepared structured skills."""
		required = normalize_skill_entries(getattr(job, 'required_skills', None))
		if required:
			return required
		fallback_source = job.requirements or job.description or job.title
		return normalize_skill_entries(fallback_source)

	def get_candidate_skills(candidate: MatchingCandidateInput) -> list[dict[str, Any]]:
		"""Deprecated reference; MatchingOrchestrator normalizes stored candidate skills."""
		has_skill = normalize_vector_skill_entries(getattr(candidate, 'has_skill', None), default_priority='Neutral')
		if has_skill:
			return has_skill
		fallback_source = candidate.skills
		if fallback_source is None:
			return []
		return normalize_vector_skill_entries(fallback_source, default_priority='Neutral')

	async def build_skill_embedding_cache(jobs: list[MatchingJobInput], candidates: list[MatchingCandidateInput]) -> dict[str, list[float]]:
		"""Deprecated reference; SkillMatchingService owns skill embedding/resolution."""
		skill_embeddings: dict[str, list[float]] = {}
		for job in jobs:
			for entry in get_required_skills(job):
				name = entry.get('name')
				embedding = entry.get('embedding')
				if not name or not isinstance(embedding, list) or not embedding:
					continue
				key = name.strip().lower()
				if key and key not in skill_embeddings:
					skill_embeddings[key] = [float(value) for value in embedding]
		for candidate in candidates:
			for entry in get_candidate_skills(candidate):
				name = entry.get('name')
				embedding = entry.get('embedding')
				if not name or not isinstance(embedding, list) or not embedding:
					continue
				key = name.strip().lower()
				if key and key not in skill_embeddings:
					skill_embeddings[key] = [float(value) for value in embedding]

		if not skill_embeddings:
			return {}

		return skill_embeddings

	def cosine_similarity(left: list[float] | tuple[float, ...], right: list[float] | tuple[float, ...]) -> float:
		"""Deprecated skill scorer; use SkillMatchingService.match."""
		if not left or not right:
			return 0.0
		length = min(len(left), len(right))
		if length == 0:
			return 0.0
		dot_product = sum(float(left[index]) * float(right[index]) for index in range(length))
		left_norm = sum(float(left[index]) ** 2 for index in range(length)) ** 0.5
		right_norm = sum(float(right[index]) ** 2 for index in range(length)) ** 0.5
		if left_norm == 0 or right_norm == 0:
			return 0.0
		return max(0.0, min(1.0, dot_product / (left_norm * right_norm)))

	def lexical_similarity(left_name: str, right_name: str) -> float:
		"""Deprecated reference; use SkillMatchingService canonical/name resolution."""
		left_text = normalize_text(left_name).lower()
		right_text = normalize_text(right_name).lower()
		if not left_text or not right_text:
			return 0.0
		if left_text == right_text:
			return 1.0
		if left_text in right_text or right_text in left_text:
			return 0.9
		left_tokens = {token for token in re.split(r'[^\wäöüß]+', left_text) if len(token) > 1}
		right_tokens = {token for token in re.split(r'[^\wäöüß]+', right_text) if len(token) > 1}
		if not left_tokens or not right_tokens:
			return 0.0
		intersection = len(left_tokens & right_tokens)
		union = len(left_tokens | right_tokens)
		return intersection / union if union else 0.0

	def skill_weight(priority: Any) -> float:
		"""Deprecated reference; SkillMatchingService owns priority weights and gates."""
		priority_text = normalize_text(priority).lower().replace('-', '_').replace(' ', '_')
		if priority_text == 'mandatory':
			return 2.0
		if priority_text in {'nicetohave', 'nice_to_have'}:
			return 1.0
		return 1.0

	def summarize_skill_name(name: str) -> str:
		return normalize_text(name) or 'Unbekannter Skill'

	def score_skill_pair(job: MatchingJobInput, candidate: MatchingCandidateInput, skill_embeddings: dict[str, list[float]]) -> dict[str, Any]:
		"""Deprecated reference; productive pairs use MatchingOrchestrator.match_skill_matrix."""
		job_skills = get_required_skills(job)
		candidate_skills = get_candidate_skills(candidate)
		job_title = job.title or 'Unbenannte Stelle'
		candidate_name = candidate.name or f'Kandidat {candidate.id}'

		if not job_skills or not candidate_skills:
			return {
				'jobId': str(job.id) if job.id is not None else '',
				'jobTitle': job_title,
				'candidateId': str(candidate.id),
				'candidateName': candidate_name,
				'score': 0,
				'strengths': [],
				'weaknesses': [skill['name'] for skill in job_skills[:3]] or ['Keine Skills vorhanden'],
				'summary': f"{candidate_name} deckt 0/{max(1, len(job_skills))} erforderliche Skills für {job_title} ab.",
				'matchedSkills': [],
			}

		candidate_vectors = {
			entry['name'].strip().lower(): skill_embeddings.get(entry['name'].strip().lower())
			for entry in candidate_skills
			if entry.get('name')
		}
		job_vectors = {
			entry['name'].strip().lower(): skill_embeddings.get(entry['name'].strip().lower())
			for entry in job_skills
			if entry.get('name')
		}

		matched_skills: list[dict[str, Any]] = []
		missing_skills: list[str] = []
		weighted_sum = 0.0
		total_weight = 0.0

		for job_skill in job_skills:
			job_name = job_skill['name'].strip().lower()
			job_vector = job_vectors.get(job_name)
			best_similarity = 0.0
			best_candidate_name = ''
			best_candidate_category = None
			for candidate_skill in candidate_skills:
				candidate_skill_key = candidate_skill['name'].strip().lower()
				candidate_vector = candidate_vectors.get(candidate_skill_key)
				if job_vector is not None and candidate_vector is not None:
					similarity = cosine_similarity(job_vector, candidate_vector)
				else:
					similarity = lexical_similarity(job_skill['name'], candidate_skill['name'])
				if similarity > best_similarity:
					best_similarity = similarity
					best_candidate_name = candidate_skill['name']
					best_candidate_category = candidate_skill.get('category')

			weight = skill_weight(job_skill.get('priority'))
			total_weight += weight
			weighted_sum += weight * best_similarity
			matched_skills.append({
				'jobSkill': job_skill['name'],
				'jobSkillCategory': job_skill.get('category'),
				'candidateSkill': best_candidate_name,
				'candidateSkillCategory': best_candidate_category,
				'similarity': round(best_similarity, 4),
				'priority': job_skill.get('priority') or 'Mandatory',
			})
			if best_similarity < 0.65:
				missing_skills.append(job_skill['name'])

		score = round((weighted_sum / total_weight) * 100) if total_weight > 0 else 0
		score = max(0, min(100, score))
		matched_skills.sort(key=lambda item: item['similarity'], reverse=True)

		strengths: list[str] = []
		for match in matched_skills:
			if match['similarity'] < 0.75:
				continue
			if match['candidateSkill']:
				strengths.append(f"{summarize_skill_name(match['jobSkill'])} ↔ {summarize_skill_name(match['candidateSkill'])}")
			else:
				strengths.append(summarize_skill_name(match['jobSkill']))
			if len(strengths) >= 3:
				break
		if score >= 80:
			strengths.append('Sehr starker Skill-Fit')

		weaknesses: list[str] = []
		for skill_name in missing_skills:
			if len(weaknesses) >= 3:
				break
			weaknesses.append(f"{skill_name} nur schwach oder gar nicht abgedeckt")
		if score < 40:
			weaknesses.append('Gesamtfit eher schwach')

		required_count = max(1, len(job_skills))
		covered_count = sum(1 for match in matched_skills if match['similarity'] >= 0.65)
		summary = (
			f"{candidate_name} deckt {covered_count}/{required_count} erforderliche Skills für "
			f"{job_title} ab."
		)

		return {
			'jobId': str(job.id) if job.id is not None else '',
			'jobTitle': job_title,
			'candidateId': str(candidate.id),
			'candidateName': candidate_name,
			'score': score,
			'strengths': strengths[:4],
			'weaknesses': weaknesses[:3],
			'summary': summary,
			'matchedSkills': matched_skills,
		}

	def filter_skills_by_category(skills: list[dict[str, Any]], category: str | None) -> list[dict[str, Any]]:
		if category is None:
			return skills
		return [skill for skill in skills if skill.get('category') == category]

	def score_vector_pair_for_skills(job: MatchingJobInput, candidate: MatchingCandidateInput, job_skills: list[dict[str, Any]], candidate_skills: list[dict[str, Any]], skill_embeddings: dict[str, list[float]]) -> dict[str, Any]:
		"""Deprecated reference; SkillMatchingService supplies total/category coverage."""
		job_title = job.title or 'Unbenannte Stelle'
		candidate_name = candidate.name or f'Kandidat {candidate.id}'

		if not job_skills or not candidate_skills:
			return {
				'jobId': str(job.id) if job.id is not None else '',
				'jobTitle': job_title,
				'candidateId': str(candidate.id),
				'candidateName': candidate_name,
				'score': 0,
				'strengths': [],
				'weaknesses': [skill['name'] for skill in job_skills[:3]] or ['Keine Skills vorhanden'],
				'summary': f"{candidate_name} deckt 0/{max(1, len(job_skills))} erforderliche Skills für {job_title} ab.",
				'matchedSkills': [],
			}

		matched_skills: list[dict[str, Any]] = []
		missing_skills: list[str] = []
		weighted_sum = 0.0
		total_weight = 0.0

		for job_skill in job_skills:
			job_vector = job_skill.get('embedding')
			if job_vector is None:
				continue
			best_similarity = 0.0
			best_candidate_name = ''
			best_candidate_category = None
			for candidate_skill in candidate_skills:
				candidate_vector = candidate_skill.get('embedding')
				if candidate_vector is None:
					continue
				similarity = cosine_similarity(job_vector, candidate_vector)
				if similarity > best_similarity:
					best_similarity = similarity
					best_candidate_name = candidate_skill['name']
					best_candidate_category = candidate_skill.get('category')

			weight = skill_weight(job_skill.get('priority'))
			total_weight += weight
			weighted_sum += weight * best_similarity
			matched_skills.append({
				'jobSkill': job_skill['name'],
				'jobSkillCategory': job_skill.get('category'),
				'candidateSkill': best_candidate_name,
				'candidateSkillCategory': best_candidate_category,
				'similarity': round(best_similarity, 4),
				'priority': job_skill.get('priority') or 'Mandatory',
			})
			if best_similarity < 0.65:
				missing_skills.append(job_skill['name'])

		score = round((weighted_sum / total_weight) * 100) if total_weight > 0 else 0
		score = max(0, min(100, score))
		matched_skills.sort(key=lambda item: item['similarity'], reverse=True)

		strengths: list[str] = []
		for match in matched_skills:
			if match['similarity'] < 0.75:
				continue
			if match['candidateSkill']:
				strengths.append(f"{summarize_skill_name(match['jobSkill'])} ↔ {summarize_skill_name(match['candidateSkill'])}")
			else:
				strengths.append(summarize_skill_name(match['jobSkill']))
			if len(strengths) >= 3:
				break
		if score >= 80:
			strengths.append('Sehr starker Skill-Fit')

		weaknesses: list[str] = []
		for skill_name in missing_skills:
			if len(weaknesses) >= 3:
				break
			weaknesses.append(f"{skill_name} nur schwach oder gar nicht abgedeckt")
		if score < 40:
			weaknesses.append('Gesamtfit eher schwach')

		required_count = max(1, len(job_skills))
		covered_count = sum(1 for match in matched_skills if match['similarity'] >= 0.65)
		summary = (
			f"{candidate_name} deckt {covered_count}/{required_count} erforderliche Skills für "
			f"{job_title} ab."
		)

		return {
			'jobId': str(job.id) if job.id is not None else '',
			'jobTitle': job_title,
			'candidateId': str(candidate.id),
			'candidateName': candidate_name,
			'score': score,
			'strengths': strengths[:4],
			'weaknesses': weaknesses[:3],
			'summary': summary,
			'matchedSkills': matched_skills,
		}

	def score_vector_pair(job: MatchingJobInput, candidate: MatchingCandidateInput, skill_embeddings: dict[str, list[float]]) -> dict[str, Any]:
		"""Deprecated reference; productive pairs use MatchingOrchestrator.match_skill_matrix."""
		job_skills = normalize_vector_skill_entries(getattr(job, 'required_skills', None))
		candidate_skills = normalize_vector_skill_entries(getattr(candidate, 'has_skill', None), default_priority='Neutral')
		overall = score_vector_pair_for_skills(job, candidate, job_skills, candidate_skills, skill_embeddings)
		hard = score_vector_pair_for_skills(
			job,
			candidate,
			filter_skills_by_category(job_skills, 'HardSkill'),
			filter_skills_by_category(candidate_skills, 'HardSkill'),
			skill_embeddings,
		)
		soft = score_vector_pair_for_skills(
			job,
			candidate,
			filter_skills_by_category(job_skills, 'SoftSkill'),
			filter_skills_by_category(candidate_skills, 'SoftSkill'),
			skill_embeddings,
		)
		return {
			**overall,
			'vectorScore': overall['score'] / 100 if overall['score'] else 0.0,
			'hardSkillScore': hard['score'] / 100 if hard['score'] else 0.0,
			'softSkillScore': soft['score'] / 100 if soft['score'] else 0.0,
		}

	@router.post('/match/vectormatch', response_model=VectorMatchPayload | VectorMatchNeo4jPayload)
	@requests.endpoint(method='vector', amount='-0.10', action='3D_MATCH')
	async def vector_match(payload: VectorMatchRequest, request: Request) -> VectorMatchPayload | VectorMatchNeo4jPayload:
		if payload.engine == 'neo4j':
			return await vector_match_neo4j(payload, request)
		return await run_vector_match(payload, request)

	async def run_vector_match(payload: VectorMatchRequest, request: Request) -> VectorMatchPayload:
		if db_service is None:
			raise HTTPException(status_code=503, detail='Neo4j service is not available')

		jobs_raw, candidates_raw, missing_jobs, missing_candidates = await load_vectormatch_inputs(payload)
		jobs = [MatchingJobInput.model_validate(job) for job in jobs_raw]
		candidates = [MatchingCandidateInput.model_validate(candidate) for candidate in candidates_raw]
		rows, matched_at = await central_skill_matrix(jobs, candidates, request, payload.engine)

		rows.sort(key=lambda item: item['score'], reverse=True)
		jobs_ranked = [
			{
				'jobId': str(job.id) if job.id is not None else '',
				'jobTitle': job.title,
				'results': sorted(
					[pair for pair in rows if pair['jobId'] == (str(job.id) if job.id is not None else '')],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for job in jobs
		]
		candidates_ranked = [
			{
				'candidateId': str(candidate.id),
				'candidateName': candidate.name,
				'results': sorted(
					[pair for pair in rows if pair['candidateId'] == str(candidate.id)],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for candidate in candidates
		]

		return VectorMatchPayload(
			pairsPersisted=True,
			mode='vectormatch',
			model=f'graph-rag-{payload.engine}-skill-match',
			embeddingModel=settings.resolved_embedding_model,
			matchedAt=matched_at.isoformat(),
			jobs=[{'id': job.id, 'title': job.title} for job in jobs],
			candidates=[{'id': candidate.id, 'name': candidate.name} for candidate in candidates],
			matrix=[VectorMatchRow(**row) for row in rows],
			jobsRanked=jobs_ranked,
			candidatesRanked=candidates_ranked,
			missingJobIds=missing_jobs,
			missingCandidateIds=missing_candidates,
		)

	@router.post(SKILL_MATCHING_API_PATH, response_model=SkillMatchingResponse)
	async def skill_match(payload: SkillMatchingRequest) -> SkillMatchingResponse:
		if skill_matching_service is None:
			raise HTTPException(status_code=503, detail='Skill matching services are not available')

		result = await skill_matching_service.match(
			[
				RequiredSkill(name=skill.name, priority=skill.priority)
				for skill in payload.need_skills
			],
			payload.has_skills,
		)
		return SkillMatchingResponse(
			score=result.score,
			qualified=result.qualified,
			cutoff=settings.skill_matching_cutoff,
			matches=[SkillMatchItem.model_validate(asdict(match)) for match in result.matches],
			missing_skills=[
				SkillMissingItem(name=match.need_skill, priority=match.priority, reason=match.reason)
				for match in result.missing_skills
			],
		)

	@router.post('/match/vectormatch-selected', response_model=SelectedSkillResponse)
	@requests.endpoint(method='vector', amount=None, action=None, selection=True)
	async def vector_match_selected(payload: SelectedSkillRequest, request: Request) -> SelectedSkillResponse:
		groups: dict[int, set[int]] = {}
		for pair in payload.pairs:
			groups.setdefault(pair.job_id, set()).add(pair.candidate_id)
		tasks = []
		for job_id, candidate_ids in groups.items():
			task = await requests.skill_child(request, job_id, sorted(candidate_ids), payload.engine)
			if task is not None:
				tasks.append(task)
		if tasks:
			await asyncio.wait(tasks)
		children = await billing_store.sync_matching_children(
			request.state.matching_run_id, request.state.matching_run_owner,
		)
		failures = list(payload.localFailures)
		rows: dict[tuple[str, str], VectorMatchRow] = {}
		pending = False
		blocked = False
		model = None
		for child in children:
			job_id = int(child['child_key'])
			if child['stage'] in {'queued', 'preparing', 'matching', 'blocked_credits'}:
				pending = True
				blocked |= child['stage'] == 'blocked_credits'
				continue
			result = child['result_payload']
			if result is not None and child['stage'] in {'completed', 'completed_with_errors', 'needs_review'}:
				model = result.get('model') or model
				child_rows = [VectorMatchRow.model_validate(value) for value in result['matrix']]
				for row in child_rows:
					rows[(row.jobId, row.candidateId)] = row
				missing_in_graph = set(map(str, result.get('missingCandidateIds', [])))
				for candidate_id in missing_in_graph:
					failures.append(KiMatchPairFailure(
						jobId=str(job_id), candidateId=candidate_id, error='Kein Eintrag in Neo4j',
					))
				if child['needs_review_candidate_ids']:
					for candidate_id in child['needs_review_candidate_ids']:
						failures.append(KiMatchPairFailure(
							jobId=str(job_id), candidateId=candidate_id,
							error=UNCERTAIN_PROVIDER_RESULT_MESSAGE,
						))
			else:
				for candidate_id in sorted(groups[job_id]):
					failures.append(KiMatchPairFailure(
						jobId=str(job_id), candidateId=str(candidate_id),
						error=f"Teilmatching fehlgeschlagen: {child['error_code'] or child['stage']}",
					))
		if pending:
			if blocked:
				await billing_store.block_matching_run(request.state.matching_run_id, 'child_blocked_credits')
			raise MatchingPendingError([])
		results = sorted(rows.values(), key=lambda row: row.score, reverse=True)
		return SelectedSkillResponse(
			engine=payload.engine, model=model, results=results, failures=failures,
			selectedCount=payload.selectedCount or len(payload.pairs) + len(payload.localFailures),
			matchedCount=len(results), failedCount=len(failures),
		)

	async def build_vector_matrix(jobs: list[MatchingJobInput], candidates: list[MatchingCandidateInput], mode: str, model_name: str, request: Request) -> MatchingMatrixPayload:
		engine = 'neo4j' if 'neo4j' in model_name else 'python'
		rows, matched_at = await central_skill_matrix(jobs, candidates, request, engine)
		rows.sort(key=lambda item: item['score'], reverse=True)
		jobs_ranked = [
			{
				'jobId': str(job.id) if job.id is not None else '',
				'jobTitle': job.title,
				'results': sorted(
					[pair for pair in rows if pair['jobId'] == (str(job.id) if job.id is not None else '')],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for job in jobs
		]
		candidates_ranked = [
			{
				'candidateId': str(candidate.id),
				'candidateName': candidate.name,
				'results': sorted(
					[pair for pair in rows if pair['candidateId'] == str(candidate.id)],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for candidate in candidates
		]
		return MatchingMatrixPayload(
			pairsPersisted=True,
			type='matrix',
			mode=mode,
			model=model_name,
			embeddingModel=settings.resolved_embedding_model,
			matchedAt=matched_at.isoformat(),
			jobs=[{'id': job.id, 'title': job.title} for job in jobs],
			candidates=[{'id': candidate.id, 'name': candidate.name} for candidate in candidates],
			matrix=rows,
			jobsRanked=jobs_ranked,
			candidatesRanked=candidates_ranked,
		)

	def build_neo4j_vector_result(row: dict[str, Any]) -> dict[str, Any]:
		"""Deprecated reference adapter; productive rows already contain central category scores."""
		matched_skills = [
			{
				'jobSkill': item.get('jobSkill'),
				'jobSkillCategory': normalize_skill_category(item.get('jobSkillCategory')),
				'candidateSkill': item.get('candidateSkill'),
				'candidateSkillCategory': normalize_skill_category(item.get('candidateSkillCategory')),
				'similarity': round(float(item.get('similarity') or 0.0), 4),
				'priority': item.get('priority') or 'Mandatory',
			}
			for item in row.get('matchedSkills', [])
			if item.get('jobSkill') and item.get('candidateSkill')
		]
		matched_skills.sort(key=lambda item: item['similarity'], reverse=True)

		def category_score(category: str) -> float:
			"""Deprecated reference; use category assessments from SkillMatchingService."""
			category_matches = [
				match
				for match in matched_skills
				if match.get('jobSkillCategory') == category or match.get('candidateSkillCategory') == category
			]
			if not category_matches:
				return 0.0
			best_matches: dict[str, dict[str, Any]] = {}
			for match in category_matches:
				key = match['jobSkill'].strip().lower()
				current = best_matches.get(key)
				if current is None or match['similarity'] > current['similarity']:
					best_matches[key] = match
			weighted_sum = 0.0
			total_weight = 0.0
			for match in best_matches.values():
				weight = skill_weight(match.get('priority'))
				total_weight += weight
				weighted_sum += weight * match['similarity']
			if total_weight <= 0:
				return 0.0
			return max(0.0, min(1.0, weighted_sum / total_weight))

		score = max(0, min(100, int(row.get('score') or 0)))
		vector_score_value = row.get('vectorScore')
		if vector_score_value is None:
			vector_score = score / 100 if score else 0.0
		else:
			vector_score = max(0.0, min(1.0, float(vector_score_value)))
		hard_skill_score_value = row.get('hardSkillScore')
		if hard_skill_score_value is None:
			hard_skill_score = category_score('HardSkill')
		else:
			hard_skill_score = max(0.0, min(1.0, float(hard_skill_score_value)))
		soft_skill_score_value = row.get('softSkillScore')
		if soft_skill_score_value is None:
			soft_skill_score = category_score('SoftSkill')
		else:
			soft_skill_score = max(0.0, min(1.0, float(soft_skill_score_value)))
		job_title = row.get('jobTitle') or 'Unbenannte Stelle'
		candidate_name = row.get('candidateName') or f'Kandidat {row.get("candidateId")}'

		strengths: list[str] = []
		for match in matched_skills:
			if match['similarity'] < 0.75:
				continue
			strengths.append(
				f"{summarize_skill_name(match['jobSkill'])} ↔ {summarize_skill_name(match['candidateSkill'])}"
			)
			if len(strengths) >= 3:
				break
		if score >= 80:
			strengths.append('Sehr starker Skill-Fit')

		weaknesses: list[str] = []
		for match in matched_skills:
			if match['similarity'] >= 0.65:
				continue
			weaknesses.append(f"{summarize_skill_name(match['jobSkill'])} nur schwach oder gar nicht abgedeckt")
			if len(weaknesses) >= 3:
				break
		if score < 40:
			weaknesses.append('Gesamtfit eher schwach')

		covered_count = sum(1 for match in matched_skills if match['similarity'] >= 0.65)
		required_count = max(1, len(matched_skills))
		summary = (
			f"{candidate_name} deckt {covered_count}/{required_count} erforderliche Skills für "
			f"{job_title} ab."
		)

		return {
			'jobId': str(row.get('jobId') or ''),
			'jobTitle': job_title,
			'candidateId': str(row.get('candidateId') or ''),
			'candidateName': candidate_name,
			'score': score,
			'vectorScore': vector_score,
			'hardSkillScore': hard_skill_score,
			'softSkillScore': soft_skill_score,
			'strengths': strengths[:4],
			'weaknesses': weaknesses[:3],
			'summary': summary,
			'matchedSkills': matched_skills,
		}

	def _score_pair(job: MatchingJobInput, candidate: MatchingCandidateInput, weights: dict[str, int] | None = None) -> dict[str, Any]:
		"""Deprecated reference; no lexical fallback for central skill or selected AI matching."""
		job_terms = build_job_text_terms(job)
		candidate_terms = build_candidate_terms(candidate)
		candidate_general_terms = build_candidate_general_terms(candidate)
		field_scores: list[dict[str, Any]] = []
		total_weight = 0.0
		total_score = 0.0

		for field_key, candidate_attr, label, base_weight in field_profiles:
			weight_override = (weights or {}).get(field_key, 0)

			field_weight = weight_factor(base_weight, weight_override)
			if field_key == 'location':
				coverage, shared_terms = location_score(job, candidate)
			elif field_key == 'cultural_fit':
				coverage, shared_terms = general_fit_score(job_terms_for('cultural_fit', job), candidate_general_terms)
			else:
				job_terms_for_field = job_terms_for(field_key, job)
				candidate_value = getattr(candidate, candidate_attr) if candidate_attr else None
				coverage, shared_terms = overlap_score(job_terms_for_field, candidate_value)

			contribution = field_weight * coverage
			total_weight += field_weight
			total_score += contribution
			field_scores.append({
				'key': field_key,
				'label': label,
				'weight': field_weight,
				'coverage': coverage,
				'shared_terms': shared_terms,
				'contribution': contribution,
			})

		if total_weight > 0:
			score = round((total_score / total_weight) * 100)
		else:
			score = 0
		score = max(0, min(100, score))
		field_scores.sort(key=lambda item: item['contribution'], reverse=True)
		return {
			'jobId': str(job.id) if job.id is not None else '',
			'jobTitle': job.title or 'Unbenannte Stelle',
			'candidateId': str(candidate.id),
			'candidateName': candidate.name or f'Kandidat {candidate.id}',
			'score': score,
			'fieldScores': field_scores,
		}

	def build_strengths(job: MatchingJobInput, candidate: MatchingCandidateInput, pair: dict[str, Any]) -> list[str]:
		strengths: list[str] = []
		field_scores = pair['fieldScores']
		for item in field_scores[:3]:
			if item['contribution'] <= 0:
				continue
			shared_terms = item['shared_terms'][:4]
			if item['key'] == 'location' and item['coverage'] >= 0.7:
				strengths.append('Standort passt')
			elif shared_terms:
				strengths.append(f"{item['label']}: {', '.join(shared_terms)}")
			else:
				strengths.append(item['label'])
		if pair['score'] >= 80:
			strengths.append('Sehr starker Gesamtfit')
		return strengths[:4]

	def build_weaknesses(job: MatchingJobInput, candidate: MatchingCandidateInput, pair: dict[str, Any]) -> list[str]:
		weaknesses: list[str] = []
		field_scores = pair['fieldScores']
		low_fields = [item for item in field_scores if item['coverage'] <= 0.15]
		for item in low_fields[:2]:
			if item['key'] == 'location' and normalize_text(candidate.location) and normalize_text(job.location) and normalize_text(candidate.location).lower() != normalize_text(job.location).lower():
				weaknesses.append('Standort weicht ab')
			elif item['key'] == 'skills':
				weaknesses.append('Wenig direkte Skill-Überschneidung')
			elif item['key'] == 'education':
				weaknesses.append('Ausbildungsprofil passt nur teilweise')
			elif item['key'] == 'languages':
				weaknesses.append('Sprachprofil passt nur teilweise')
			else:
				weaknesses.append(f"{item['label']} schwach")
		if pair['score'] < 40:
			weaknesses.append('Gesamtfit eher schwach')
		return weaknesses[:3]

	def score_pair(job: MatchingJobInput, candidate: MatchingCandidateInput, weights: dict[str, int] | None = None) -> dict[str, Any]:
		"""Deprecated reference; use match_skill_matrix or explicitly selected match_ai_pair."""
		pair = _score_pair(job, candidate, weights)
		strengths = build_strengths(job, candidate, pair)
		weaknesses = build_weaknesses(job, candidate, pair)
		summary = f"{candidate.name or 'Kandidat'} erzielt {pair['score']}% für {job.title or 'die Stelle'}."
		hard_skill_score = next((item['coverage'] for item in pair['fieldScores'] if item['key'] == 'skills'), pair['score'] / 100 if pair['score'] else 0.0)
		soft_skill_score = next((item['coverage'] for item in pair['fieldScores'] if item['key'] == 'cultural_fit'), pair['score'] / 100 if pair['score'] else 0.0)

		return {
			'jobId': pair['jobId'],
			'jobTitle': pair['jobTitle'],
			'candidateId': pair['candidateId'],
			'candidateName': pair['candidateName'],
			'score': pair['score'],
			'vectorScore': pair['score'] / 100 if pair['score'] else 0.0,
			'hardSkillScore': hard_skill_score,
			'softSkillScore': soft_skill_score,
			'strengths': strengths,
			'weaknesses': weaknesses,
			'summary': summary,
		}

	def build_results(job: MatchingJobInput, candidates: list[MatchingCandidateInput], weights: dict[str, int] | None = None) -> MatchingResultsPayload:
		"""Deprecated reference; productive result builders consume central pair rows."""
		items = []
		for candidate in candidates:
			pair = score_pair(job, candidate, weights)
			items.append(
				MatchingResultItem(
					candidateId=pair['candidateId'],
					candidateName=pair['candidateName'],
					score=pair['score'],
					strengths=pair['strengths'],
					weaknesses=pair['weaknesses'],
					summary=pair['summary'],
				)
			)
		items.sort(key=lambda item: item.score, reverse=True)
		return MatchingResultsPayload(results=items)

	def build_matrix(jobs: list[MatchingJobInput], candidates: list[MatchingCandidateInput], mode: str, weights: dict[str, int] | None = None) -> MatchingMatrixPayload:
		"""Deprecated reference; use build_vector_matrix and MatchingOrchestrator."""
		rows = []
		for job in jobs:
			for candidate in candidates:
				rows.append(score_pair(job, candidate, weights))
		rows.sort(key=lambda item: item['score'], reverse=True)
		jobs_ranked = [
			{
				'jobId': str(job.id) if job.id is not None else '',
				'jobTitle': job.title,
				'results': sorted(
					[pair for pair in rows if pair['jobId'] == (str(job.id) if job.id is not None else '')],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for job in jobs
		]
		candidates_ranked = [
			{
				'candidateId': str(candidate.id),
				'candidateName': candidate.name,
				'results': sorted(
					[pair for pair in rows if pair['candidateId'] == str(candidate.id)],
					key=lambda item: item['score'],
					reverse=True,
				),
			}
			for candidate in candidates
		]
		return MatchingMatrixPayload(
			type='matrix',
			mode=mode,
			model='graph-rag-deterministic-matching',
			matchedAt=datetime.now(timezone.utc).isoformat(),
			jobs=[{'id': job.id, 'title': job.title} for job in jobs],
			candidates=[{'id': candidate.id, 'name': candidate.name} for candidate in candidates],
			matrix=rows,
			jobsRanked=jobs_ranked,
			candidatesRanked=candidates_ranked,
		)

	@router.post('/match/external/run', response_model=MatchingResultsPayload)
	@requests.endpoint(method='vector', amount='-1.00', action='AI_MATCH')
	async def external_run(payload: MatchingRunRequest, request: Request) -> MatchingResultsPayload:
		if not payload.candidates:
			raise HTTPException(status_code=400, detail='Mindestens ein Kandidat ist erforderlich')
		if not payload.job.title and not payload.job.description and not payload.job.requirements:
			raise HTTPException(status_code=400, detail='Stellentitel, Beschreibung oder Anforderungen sind erforderlich')
		rows, _matched_at = await central_skill_matrix([payload.job], payload.candidates, request)
		items = [MatchingResultItem.model_validate(pair) for pair in rows]
		items.sort(key=lambda item: item.score, reverse=True)
		return MatchingResultsPayload(results=items, pairsPersisted=True)

	@router.post('/match/external/matrix', response_model=MatchingMatrixPayload)
	@requests.endpoint(method='vector', amount='-0.10', action='3D_MATCH')
	async def external_matrix(payload: MatchingMatrixRequest, request: Request) -> MatchingMatrixPayload:
		if not payload.jobs:
			raise HTTPException(status_code=400, detail='Mindestens eine Stelle ist erforderlich')
		if not payload.candidates:
			raise HTTPException(status_code=400, detail='Mindestens ein Kandidat ist erforderlich')
		if payload.engine == 'neo4j':
			return await external_matrix_neo4j(payload, request)
		return await build_vector_matrix(payload.jobs, payload.candidates, payload.mode, 'graph-rag-vector-matrix', request)

	@router.post('/match/external/matrix_neo4j', response_model=MatchingMatrixPayload)
	@requests.endpoint(method='vector', amount='-0.10', action='3D_MATCH')
	async def external_matrix_neo4j(payload: MatchingMatrixRequest, request: Request) -> MatchingMatrixPayload:
		if not payload.jobs:
			raise HTTPException(status_code=400, detail='Mindestens eine Stelle ist erforderlich')
		if not payload.candidates:
			raise HTTPException(status_code=400, detail='Mindestens ein Kandidat ist erforderlich')
		return await build_vector_matrix(payload.jobs, payload.candidates, payload.mode, 'graph-rag-neo4j-skill-vector-match', request)

	@router.post('/match/ki_match_pairs', response_model=KiMatchPairsResponse)
	@requests.endpoint(method='ai', amount='-1.00', action='AI_MATCH')
	async def ki_match_pairs(payload: KiMatchPairsRequest, request: Request) -> KiMatchPairsResponse:
		if orchestrator is None:
			raise HTTPException(status_code=503, detail='Matching service is not available')
		if not payload.pairs or len(payload.pairs) > 20:
			raise HTTPException(status_code=400, detail='Zwischen 1 und 20 explizite Paarungen sind erforderlich')
		results = []
		failures = []
		for pair in payload.pairs:
			try:
				results.append(await orchestrator.match_ai_pair(
					str(pair.job_id).strip(), str(pair.candidate_id).strip(),
					run_id=request.state.matching_run_id, on_plan=request.state.matching_on_plan,
				))
			except MatchingPendingError:
				raise
			except (ValueError, RuntimeError, psycopg.Error, httpx.HTTPError) as error:
				logging.getLogger(__name__).exception('AI-Paarmatching fehlgeschlagen')
				failures.append(KiMatchPairFailure(
					jobId=str(pair.job_id), jobTitle=pair.job_title,
					candidateId=str(pair.candidate_id), candidateName=pair.candidate_name,
					error=public_ai_matching_error(error),
				))
		results.sort(key=lambda result: result.score, reverse=True)
		return KiMatchPairsResponse(
			results=results, failures=failures, pairsPersisted=True, selectedCount=len(payload.pairs),
			matchedCount=len(results), failedCount=len(failures), timestamp=datetime.now(timezone.utc).isoformat(),
			model=getattr(llm_service, 'chat_model', None),
		)

	async def _deprecated_ki_match_pairs(payload: KiMatchPairsRequest, request: Request) -> KiMatchPairsResponse:
		"""Deprecated: nicht registrierte Referenz des alten AI-/Overlap-Fallbacks."""
		if db_service is None or llm_service is None:
			raise HTTPException(status_code=503, detail='Matching service is not available')
		if not payload.pairs:
			raise HTTPException(status_code=400, detail='Mindestens eine Paarung ist erforderlich')
		if len(payload.pairs) > 20:
			raise HTTPException(status_code=400, detail='Maximal 20 Paarungen pro Anfrage erlaubt')
		if billing_service is not None:
			await billing_service.charge(request, '-1.00', 'AI_MATCH', note='ki match pairs')

		postgres_store = getattr(db_service, 'postgres_store', None) or getattr(llm_service, 'postgres_store', None)
		results: list[KiMatchPairResult] = []
		failures: list[KiMatchPairFailure] = []
		pairs_by_job: dict[str, list[KiMatchPairInput]] = {}
		for pair in payload.pairs:
			pairs_by_job.setdefault(str(pair.job_id).strip(), []).append(pair)

		for job_id, pairs_for_job in pairs_by_job.items():
			job_text_payload = await postgres_store.get_job_text(job_id) if postgres_store is not None else None
			if job_text_payload is None:
				for pair in pairs_for_job:
					failures.append(
						KiMatchPairFailure(
							jobId=str(pair.job_id).strip() or None,
							jobTitle=pair.job_title,
							candidateId=str(pair.candidate_id).strip() or None,
							candidateName=pair.candidate_name,
							error='Stelle nicht gefunden',
						),
					)
				continue

			job_profile = job_text_payload.get('parsed_profile_json') or {}
			job_title = str(job_text_payload.get('title') or pairs_for_job[0].job_title or job_profile.get('title') or job_id).strip()
			job_description_parts = [
				str(job_text_payload.get('raw_text')).strip() if job_text_payload.get('raw_text') else '',
				str(job_text_payload.get('description')).strip() if job_text_payload.get('description') else '',
				str(job_text_payload.get('requirements')).strip() if job_text_payload.get('requirements') else '',
			]
			job_description = '\n\n'.join(part for part in job_description_parts if part)
			if not job_description:
				job_description = str(job_profile.get('description') or job_profile.get('title') or job_title).strip()

			job_input = MatchingJobInput(
				id=job_id,
				title=job_title,
				description=job_description or None,
				requirements=job_text_payload.get('requirements'),
				location=job_text_payload.get('location'),
				type=job_text_payload.get('type') or job_profile.get('employment_type'),
			)

			candidate_inputs: list[MatchingCandidateInput] = []
			raw_candidate_payloads: list[dict[str, Any]] = []
			pair_lookup: dict[str, KiMatchPairInput] = {}
			for pair in pairs_for_job:
				candidate_id = str(pair.candidate_id).strip()
				candidate_text_payload = await postgres_store.get_candidate_text(candidate_id) if postgres_store is not None else None
				if candidate_text_payload is None:
					failures.append(
						KiMatchPairFailure(
							jobId=job_id or None,
							jobTitle=pair.job_title,
							candidateId=candidate_id or None,
							candidateName=pair.candidate_name,
							error='Kandidat nicht gefunden',
						),
					)
					continue

				# Das Geburtsdatum dient nur der Identifikation, nie dem Matching.
				candidate_profile = {key: value for key, value in (candidate_text_payload.get('profile_json') or {}).items() if key != 'birth_date'}
				candidate_name = str(candidate_text_payload.get('candidate_name') or pair.candidate_name or candidate_profile.get('name') or candidate_id).strip()
				candidate_text_parts = [
					str(candidate_text_payload.get('original_text')).strip() if candidate_text_payload.get('original_text') else '',
					str(candidate_text_payload.get('anonymized_text')).strip() if candidate_text_payload.get('anonymized_text') else '',
					str(candidate_profile.get('experience') or '').strip(),
					str(candidate_profile.get('education') or '').strip(),
				]
				candidate_text = '\n\n'.join(part for part in candidate_text_parts if part)
				candidate_inputs.append(
					MatchingCandidateInput(
						id=candidate_id,
						name=candidate_name,
						location=candidate_profile.get('location'),
						experience=candidate_text or candidate_profile.get('experience'),
						education=candidate_profile.get('education'),
						desired_salary=candidate_profile.get('desired_salary'),
						availability=candidate_profile.get('availability'),
						languages=candidate_profile.get('languages'),
						certificates=None,
						mobility=None,
						has_skill=candidate_profile.get('skills'),
						skills=candidate_profile.get('skills'),
					),
				)
				raw_candidate_payloads.append({
					**candidate_profile,
					'id': candidate_id,
					'name': candidate_name,
					'raw_text': candidate_text,
				})
				pair_lookup[candidate_id] = pair

			if not candidate_inputs:
				continue

			ranked_by_candidate: dict[str, KiMatchPairInput] = {}
			try:
				ranked = await llm_service.rerank_candidates(
					{
						**job_profile,
						'id': job_id,
						'title': job_input.title,
						'description': job_input.description,
						'requirements': job_input.requirements,
						'raw_text': job_description,
					},
					raw_candidate_payloads,
				)
				ranked_by_candidate = {
					str(item.candidate_id).strip(): item
					for item in ranked.ranked_candidates
					if str(item.candidate_id).strip()
				}
			except Exception:
				ranked_by_candidate = {}

			for candidate_input in candidate_inputs:
				candidate_id = str(candidate_input.id).strip()
				pair = pair_lookup.get(candidate_id)
				if pair is None:
					continue
				deterministic = score_pair(job_input, candidate_input, payload.weights)
				rerank_item = ranked_by_candidate.get(candidate_id)
				results.append(
					KiMatchPairResult(
						jobId=job_input.id,
						jobTitle=job_input.title,
						candidateId=candidate_input.id,
						candidateName=candidate_input.name,
						score=rerank_item.score if rerank_item is not None else deterministic['score'],
						strengths=(getattr(rerank_item, 'strengths', None) or deterministic['strengths']),
						weaknesses=(getattr(rerank_item, 'weaknesses', None) or deterministic['weaknesses']),
						summary=rerank_item.explanation if rerank_item is not None else deterministic['summary'],
						model=getattr(llm_service, 'chat_model', None),
					),
				)

		results.sort(key=lambda item: item.score, reverse=True)
		return KiMatchPairsResponse(
			results=results,
			failures=failures,
			selectedCount=len(payload.pairs),
			matchedCount=len(results),
			failedCount=len(failures),
			timestamp=datetime.now(timezone.utc).isoformat(),
			model=getattr(llm_service, 'chat_model', None),
		)

	@router.post('/match/vectormatch_neo4j', response_model=VectorMatchNeo4jPayload)
	@requests.endpoint(method='vector', amount='-0.10', action='3D_MATCH')
	async def vector_match_neo4j(payload: VectorMatchRequest, request: Request) -> VectorMatchNeo4jPayload:
		result = await run_vector_match(payload.model_copy(update={'engine': 'neo4j'}), request)
		return VectorMatchNeo4jPayload(**result.model_dump(exclude={'type', 'mode'}))

	async def _deprecated_vector_match_neo4j(payload: VectorMatchRequest, request: Request) -> VectorMatchNeo4jPayload:
		"""Deprecated: nicht registrierte Referenz des alten Cypher-Scorings."""
		if db_service is None:
			raise HTTPException(status_code=503, detail='Neo4j service is not available')

		jobs_raw, candidates_raw, missing_jobs, missing_candidates = await load_vectormatch_inputs(payload)
		job_ids = [row['id'] for row in jobs_raw if row.get('id') is not None]
		candidate_ids = [row['id'] for row in candidates_raw if row.get('id') is not None]
		rows = await db_service.get_vectormatch_neo4j_rows(job_ids, candidate_ids)
		if not rows:
			raise HTTPException(status_code=404, detail='Keine Treffer für die angegebenen Job- oder CV-IDs gefunden')
		if billing_service is not None:
			await billing_service.charge(request, '-0.10', '3D_MATCH', note='vectormatch neo4j')

		normalized_rows = [build_neo4j_vector_result(row) for row in rows]
		normalized_rows.sort(key=lambda item: item['score'], reverse=True)

		jobs_ranked = []
		for job_id in sorted({row['jobId'] for row in normalized_rows}):
			job_rows = [row for row in normalized_rows if row['jobId'] == job_id]
			jobs_ranked.append({
				'jobId': job_id,
				'jobTitle': job_rows[0]['jobTitle'] if job_rows else None,
				'results': sorted(job_rows, key=lambda item: item['score'], reverse=True),
			})

		candidates_ranked = []
		for candidate_id in sorted({row['candidateId'] for row in normalized_rows}):
			candidate_rows = [row for row in normalized_rows if row['candidateId'] == candidate_id]
			candidates_ranked.append({
				'candidateId': candidate_id,
				'candidateName': candidate_rows[0]['candidateName'] if candidate_rows else None,
				'results': sorted(candidate_rows, key=lambda item: item['score'], reverse=True),
			})

		return VectorMatchNeo4jPayload(
			model='graph-rag-neo4j-vector-matching',
			embeddingModel=settings.resolved_embedding_model,
			matchedAt=datetime.now(timezone.utc).isoformat(),
			jobs=[{'id': row['jobId'], 'title': row['jobTitle']} for row in normalized_rows],
			candidates=[{'id': row['candidateId'], 'name': row['candidateName']} for row in normalized_rows],
			matrix=[VectorMatchRow(**row) for row in normalized_rows],
			jobsRanked=jobs_ranked,
			candidatesRanked=candidates_ranked,
			missingJobIds=missing_jobs,
			missingCandidateIds=missing_candidates,
		)

	return router
