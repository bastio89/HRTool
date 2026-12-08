from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fast_cvjob_parsing.app.schemas import JobResponse
import jobs_ch_to_pdf

from models import JobProfileExtraction
from services.job_persistence import persist_job_profile
from services.llm import LLMService
from services.postgres_store import PostgresStore
from services.db import Neo4jService

from .schemas import JobsChExportRequest
from .schemas import JobsChImportRequest
from .schemas import JobsChSearchItem


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobsChExportResult:
    filename: str
    warning: str | None
    payload: bytes


@dataclass(frozen=True)
class JobsChImportItemResult:
    link: str
    job_id: str | None
    title: str | None
    imported: bool
    duplicate: bool = False
    error: str | None = None
    matchingRunId: str | None = None
    matchingStatus: str = "not_requested"
    matchingStatusUrl: str | None = None
    preparationStatus: str = "not_requested"
    preparationError: str | None = None
    preparedRevision: str | None = None


@dataclass(frozen=True)
class JobsChImportResult:
    imported: int
    failed: int
    duplicates: int
    warning: str | None
    items: list[JobsChImportItemResult]


class JobsChExportService:
    @staticmethod
    def _normalize_links(payload: JobsChExportRequest) -> list[str]:
        links: list[str] = []
        for link in payload.links:
            if isinstance(link, str):
                normalized = link.strip()
                if normalized and normalized not in links:
                    links.append(normalized)
        return links

    @staticmethod
    def _filename_component(value: str | None, fallback: str) -> str:
        cleaned = "".join(char if char.isalnum() or char in "._-" else "_" for char in (value or "")).strip("_")
        return cleaned or fallback

    @staticmethod
    def _date_component(value: str | None) -> str:
        if not value:
            return "unknown-date"
        normalized = value.strip()
        for parser in (date.fromisoformat, datetime.fromisoformat):
            try:
                parsed = parser(normalized)
                return parsed.strftime("%d-%m-%Y")
            except ValueError:
                continue
        return JobsChExportService._filename_component(normalized, "unknown-date")

    def export(self, payload: JobsChExportRequest) -> JobsChExportResult:
        links = self._normalize_links(payload)
        if not links:
            raise ValueError("Mindestens ein jobs.ch-Link ist erforderlich.")

        temp_dir = Path(tempfile.mkdtemp(prefix="hrtool-jobs-ch-"))
        pdf_outputs: list[Path] = []
        skipped_count = 0

        try:
            for link in links:
                try:
                    job = jobs_ch_to_pdf.fetch_job(link)
                    filename = "_".join([
                        self._filename_component(job.title, "job"),
                        self._filename_component(job.company, "company"),
                        self._date_component(job.date_posted),
                    ])
                    output = temp_dir / f"{filename}.pdf"
                    jobs_ch_to_pdf.write_pdf(job, output)
                    pdf_outputs.append(output)
                except (ValueError, RuntimeError, OSError):
                    skipped_count += 1

            if not pdf_outputs:
                raise RuntimeError("Kein jobs.ch-Link konnte erfolgreich in ein PDF umgewandelt werden.")

            zip_name = f"jobs-ch-pdfs-{int(temp_dir.stat().st_mtime)}.zip"
            zip_path = temp_dir / zip_name
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for pdf_path in pdf_outputs:
                    archive.write(pdf_path, arcname=pdf_path.name)

            warning = None
            if skipped_count:
                warning = f"{skipped_count} jobs.ch-Link{'s' if skipped_count != 1 else ''} wurden übersprungen."

            return JobsChExportResult(
                filename=zip_name,
                warning=warning,
                payload=zip_path.read_bytes(),
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class JobsChImportService:
    SOURCE_LABEL = "Jobs.ch-import"

    def __init__(self, *, llm_service: LLMService, postgres_store: PostgresStore, db_service: Neo4jService,
                 prepare_job: Callable[[int], Awaitable[tuple[str, int]]]) -> None:
        self.llm_service = llm_service
        self.postgres_store = postgres_store
        self.db_service = db_service
        self.prepare_job = prepare_job

    @staticmethod
    def _normalize_links(payload: JobsChImportRequest) -> list[str]:
        links: list[str] = []
        for link in payload.links:
            if isinstance(link, str):
                normalized = link.strip()
                if normalized and normalized not in links:
                    links.append(normalized)
        return links

    @staticmethod
    def _build_raw_text(job: jobs_ch_to_pdf.JobPosting) -> str:
        description = jobs_ch_to_pdf.description_to_text(job.description)
        sections = [
            job.title,
            job.company or "",
            job.location or "",
            job.employment_type or "",
            f"Veröffentlicht: {job.date_posted}" if job.date_posted else "",
            "",
            description,
            "",
            f"Quelle: {job.source_url}" if job.source_url else "",
        ]
        return "\n".join(section for section in sections if section is not None).strip()

    @staticmethod
    def _profile_from_fast_parser(job: jobs_ch_to_pdf.JobPosting, parsed_profile: JobResponse, raw_text: str) -> JobProfileExtraction:
        categorized_skills = parsed_profile.required_skills.model_dump()
        required_skills = [
            {
                'name': name,
                'category': 'SoftSkill' if category == 'soft_skills' else 'HardSkill',
                'priority': 'Mandatory',
            }
            for category, names in categorized_skills.items()
            for name in names
        ]
        requirements = [
            f"Pensum: {parsed_profile.workload_pensum}" if parsed_profile.workload_pensum else None,
            f"Arbeitsmodell: {parsed_profile.remote_work}" if parsed_profile.remote_work else None,
        ]
        return JobProfileExtraction.model_validate({
            'title': job.title or parsed_profile.job_title or 'Unknown Job',
            'company': job.company or parsed_profile.company_name,
            'location': job.location or parsed_profile.location,
            'employment_type': job.employment_type,
            'description': raw_text,
            'requirements': '\n'.join(item for item in requirements if item),
            'required_skills': required_skills,
            'required_languages': [{'name': name} for name in categorized_skills.get('language_skills', [])],
        })

    @staticmethod
    def _normalized_text_hash(text: str | None) -> str | None:
        if not isinstance(text, str):
            return None
        normalized = " ".join(text.split()).strip()
        if not normalized:
            return None
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalized_profile_hash(profile: JobProfileExtraction) -> str | None:
        try:
            payload = profile.model_dump(mode="json")
            serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        except Exception:
            return None

    async def search(self, query: str, *, limit: int = 20) -> list[JobsChSearchItem]:
        results = await asyncio.to_thread(jobs_ch_to_pdf.search_jobs, query, 30, limit)
        return [
            JobsChSearchItem(
                title=item.title,
                link=item.link,
                job_id=item.job_id,
                company=item.company,
                location=item.location,
            )
            for item in results
        ]

    async def import_links(self, payload: JobsChImportRequest, *, fast_parser: Any | None = None,
                           actor_user_id: int | None = None) -> JobsChImportResult:
        links = self._normalize_links(payload)
        if not links:
            raise ValueError("Mindestens ein jobs.ch-Link ist erforderlich.")

        items: list[JobsChImportItemResult] = []
        imported_count = 0
        failed_count = 0
        duplicate_count = 0

        for link in links:
            try:
                job = await asyncio.to_thread(jobs_ch_to_pdf.fetch_job, link)
                raw_text = self._build_raw_text(job)
                if not raw_text.strip():
                    raise RuntimeError("jobs.ch-Seite liefert keinen verwertbaren Text.")

                if payload.import_mode == 'fast_import':
                    with tempfile.TemporaryDirectory(prefix='hrtool-jobs-ch-import-') as temp_dir:
                        pdf_path = Path(temp_dir) / 'job.pdf'
                        await asyncio.to_thread(jobs_ch_to_pdf.write_pdf, job, pdf_path)
                        parsed_profile, _ = await asyncio.to_thread(fast_parser.parse_job_with_text, pdf_path.read_bytes())
                    profile = self._profile_from_fast_parser(job, parsed_profile, raw_text)
                else:
                    required_skills = await self.llm_service.extract_job_skills(raw_text)
                    if not required_skills:
                        raise RuntimeError(
                            "Die KI hat keine verwertbaren Skills aus der Stellenbeschreibung erkannt. "
                            "Der Job wurde deshalb nicht gespeichert."
                        )
                    profile = JobProfileExtraction(
                        title=job.title or "Unknown Job",
                        company=job.company,
                        location=job.location,
                        employment_type=job.employment_type,
                        description=raw_text,
                        required_skills=required_skills,
                    )

                source_hash = self._normalized_text_hash(raw_text)
                profile_hash = self._normalized_profile_hash(profile)
                # Eine Stelle gibt es nur einmal (gleiche URL oder Titel + Firma +
                # Ort): eine vorhandene Stelle wird abgeglichen statt neu
                # angelegt. Der Neo4j-Knoten traegt die UUID der Stelle.
                stored_job = await persist_job_profile(
                    postgres_store=self.postgres_store,
                    job_id=None,
                    raw_text=raw_text,
                    profile=profile,
                    source=self.SOURCE_LABEL,
                    source_hash=source_hash,
                    profile_hash=profile_hash,
                    url=job.source_url or link,
                    actor_user_id=actor_user_id,
                )
                job_id = stored_job["uuid"]
                is_duplicate = bool(stored_job["duplicate"])
                if is_duplicate:
                    duplicate_count += 1
                prepared_revision = None
                preparation_error = None
                preparation_detail = None
                if stored_job["changed"]:
                    try:
                        prepared_revision, _ = await self.prepare_job(int(stored_job["id"]))
                    except Exception as exc:
                        preparation_error = "graph_preparation_failed"
                        preparation_detail = str(exc)
                        logger.exception("jobs.ch import saved but preparation failed for %s", link)

                imported_count += 1
                items.append(
                    JobsChImportItemResult(
                        link=link,
                        job_id=job_id,
                        title=profile.title,
                        imported=True,
                        duplicate=is_duplicate,
                        matchingRunId=stored_job["matchingRunId"],
                        matchingStatus=stored_job["matchingStatus"],
                        matchingStatusUrl=f"/matching/runs/{stored_job['matchingRunId']}" if stored_job["matchingRunId"] else None,
                        preparationStatus="ready" if prepared_revision else "required" if stored_job["changed"] else "not_requested",
                        preparationError=preparation_error,
                        preparedRevision=prepared_revision,
                        error=preparation_detail,
                    )
                )
            except Exception as exc:
                failed_count += 1
                logger.exception("jobs.ch import failed for %s", link)
                items.append(
                    JobsChImportItemResult(
                        link=link,
                        job_id=None,
                        title=None,
                        imported=False,
                        error=str(exc),
                    )
                )

        if imported_count == 0:
            first_error = next((item.error for item in items if item.error), None)
            if first_error:
                raise RuntimeError(f"Kein jobs.ch-Link konnte in die Datenbank geladen werden. Erster Fehler: {first_error}")
            raise RuntimeError("Kein jobs.ch-Link konnte in die Datenbank geladen werden.")

        warning = None
        if duplicate_count and failed_count:
            warning = f"{duplicate_count} Dublette{'n' if duplicate_count != 1 else ''} erkannt, {failed_count} Link{'s' if failed_count != 1 else ''} wurden übersprungen."
        elif duplicate_count:
            warning = f"{duplicate_count} Dublette{'n' if duplicate_count != 1 else ''} erkannt und mit vorhandenen Daten abgeglichen."
        if failed_count:
            warning = warning or f"{failed_count} jobs.ch-Link{'s' if failed_count != 1 else ''} wurden übersprungen."
        preparation_failed = sum(item.preparationError is not None for item in items)
        if preparation_failed:
            preparation_warning = f"{preparation_failed} gespeicherte{'r Import benötigt' if preparation_failed == 1 else ' Importe benötigen'} noch Graph-Aufbereitung."
            warning = f"{warning} {preparation_warning}" if warning else preparation_warning

        return JobsChImportResult(
            imported=imported_count,
            failed=failed_count,
            duplicates=duplicate_count,
            warning=warning,
            items=items,
        )
