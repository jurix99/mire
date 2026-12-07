"""Catalogue partagé (entreprises, offres, compétences, sources) d'une base vers une autre, sans les comptes.

Sert à amener en production ce que la découverte a trouvé en local :

    python -m app.jobs export-catalogue catalogue.jsonl.gz   # en local
    python -m app.jobs import-catalogue catalogue.jsonl.gz   # en production (--essai : rien n'est enregistré)

Fichier JSONL compressé, une ligne par élément (« t » : source, company, job, run). Aucune donnée personnelle :
ni utilisateurs, ni process, ni évaluations, ni retours ; une source n'emporte pas qui l'a ajoutée.

Import = fusion, jamais d'écrasement :
- entreprise retrouvée par nom ou site (comme la découverte) : ses champs vides sont complétés, la levée remplacée
  seulement si celle du fichier est plus récente ; sinon créée ;
- offre retrouvée par URL : champs vides complétés, embedding et classement repris si la base n'en a pas encore
  pour le même texte ; sinon créée avec son embedding et son classement (pas de recalcul) ;
- mémoire des passages (liens de presse déjà lus, entreprises des boards déjà lues) : évite de tout relire.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
from array import array
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Date, DateTime, Numeric, inspect, select
from sqlalchemy.orm import Session, undefer

from .dedup import normalize_url, title_key
from .funding_news import FUNDING_FIELDS
from .models import Company, Job, JobSkill, RoleFamily, SearchRun, Skill, Source

log = logging.getLogger("mire.catalogue")

# Champs jamais copiés : identifiants locaux, clés recalculées, cache du logo (relu en production), ancienne note
SKIP = {
    "source": {"id", "added_by_user_id", "updated_at"},
    "company": {"id", "slug", "logo_data", "logo_content_type", "logo_fetched_at", "updated_at"},
    "job": {"id", "company_id", "source_id", "url_key", "title_key", "embedding", "score", "updated_at"},
}
# Posés après la création : les validateurs de Job (titre, description…) les remettent à zéro
DERIVED = ("embedded_at", "classified_at", "taxonomy_version")
CLASSIFICATION = ("role_family", "seniority_level", "contract_type", "salary_min_keur", "salary_max_keur",
                  "salary_kind", "market_regions", "product_sector")
SAME_TEXT = ("title", "summary", "stack", "role_type", "location")
BATCH = 500


# --- Valeurs <-> JSON ---------------------------------------------------------------------------------------


def _columns(model) -> dict:
    return {a.key: a.columns[0] for a in inspect(model).column_attrs}


def _encode(value):
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _decode(column, value):
    if value is None:
        return None
    if isinstance(column.type, DateTime):
        return datetime.fromisoformat(value)
    if isinstance(column.type, Date):
        return date.fromisoformat(value)
    if isinstance(column.type, Numeric):
        return Decimal(value)
    return value


def _dump(obj, kind: str) -> dict:
    return {k: _encode(getattr(obj, k)) for k in _columns(type(obj)) if k not in SKIP[kind]}


def _load(model, kind: str, row: dict) -> dict:
    cols = _columns(model)
    return {k: _decode(cols[k], v) for k, v in row.items() if k in cols and k not in SKIP[kind]}


def _vector(embedding) -> str | None:
    """Embedding en float32 base64 : exact et quatre fois plus court qu'en JSON."""
    if embedding is None:
        return None
    return base64.b64encode(array("f", [float(x) for x in embedding]).tobytes()).decode()


def _unvector(text: str | None) -> list[float] | None:
    if not text:
        return None
    values = array("f")
    values.frombytes(base64.b64decode(text))
    return values.tolist()


# --- Export -------------------------------------------------------------------------------------------------


def _memory_runs(db: Session) -> list[SearchRun]:
    """Derniers passages terminés dont la découverte se sert comme mémoire : presse (liens lus) et boards des
    fonds (entreprises lues depuis la dernière relecture complète)."""
    runs = []
    last_news = db.scalar(select(SearchRun).where(SearchRun.kind == "levees", SearchRun.status == "termine")
                          .order_by(SearchRun.id.desc()).limit(1))
    if last_news:
        runs.append(last_news)
    for run in db.scalars(select(SearchRun).where(SearchRun.kind == "vc_boards", SearchRun.status == "termine")
                          .order_by(SearchRun.id.desc()).limit(10)):
        runs.append(run)
        if (run.details or {}).get("full"):
            break
    return sorted(runs, key=lambda r: r.id)


def records(db: Session) -> Iterator[dict]:
    for s in db.scalars(select(Source).order_by(Source.id)):
        yield {"t": "source", **_dump(s, "source")}
    slugs = {}
    for c in db.scalars(select(Company).order_by(Company.id)):
        slugs[c.id] = c.slug
        yield {"t": "company", "key": c.slug, **_dump(c, "company")}
    sources = {i: n for i, n in db.execute(select(Source.id, Source.name))}
    skills: dict[int, list[str]] = {}
    for job_id, skill_id in db.execute(select(JobSkill.job_id, JobSkill.skill_id)):
        skills.setdefault(job_id, []).append(skill_id)
    jobs = select(Job).options(undefer(Job.embedding)).order_by(Job.id).execution_options(yield_per=BATCH)
    for j in db.scalars(jobs):
        yield {"t": "job", "company": slugs[j.company_id], "source_name": sources.get(j.source_id),
               "vector": _vector(j.embedding), "skills": sorted(skills.get(j.id, [])), **_dump(j, "job")}
        db.expunge(j)  # embedding chargé : ne pas garder 30 000 offres en mémoire
    for r in _memory_runs(db):
        yield {"t": "run", "kind": r.kind, "started_at": _encode(r.started_at),
               "finished_at": _encode(r.finished_at), "summary": r.summary, "details": r.details or {}}


def export(db: Session, path: str | Path) -> dict:
    counts: dict[str, int] = {}
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for rec in records(db):
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            counts[rec["t"]] = counts.get(rec["t"], 0) + 1
    return counts


# --- Import -------------------------------------------------------------------------------------------------


def _blank(value) -> bool:
    return value is None or value == "" or value == []


def _fill(obj, data: dict, skip=()) -> bool:
    changed = False
    for k, v in data.items():
        if k not in skip and not _blank(v) and _blank(getattr(obj, k)):
            setattr(obj, k, v)
            changed = True
    return changed


class Importer:
    def __init__(self, db: Session):
        from .agent_api import CompanyIndex

        self.db = db
        self.stats = {k: 0 for k in ("sources_created", "companies_created", "companies_completed",
                                     "jobs_created", "jobs_completed", "jobs_skipped", "runs")}
        self.sources = {s.name: s for s in db.scalars(select(Source))}
        self.index = CompanyIndex(db)
        self.companies: dict[str, int] = {}  # slug du fichier -> id en base
        self.jobs_by_url = {k: i for k, i in db.execute(select(Job.url_key, Job.id).where(Job.url_key.is_not(None)))}
        self.jobs_without_url = {(c, t): i for i, c, t in db.execute(
            select(Job.id, Job.company_id, Job.title_key).where(Job.url_key.is_(None)))}
        self.skills = set(db.scalars(select(Skill.id)))
        self.families = set(db.scalars(select(RoleFamily.id)))
        self.pending = 0

    def _flush(self, force: bool = False) -> None:
        self.pending += 1
        if force or self.pending >= BATCH:
            self.db.flush()
            self.db.expunge_all()  # 30 000 offres avec embedding : la session reste petite
            self.pending = 0

    def source(self, row: dict) -> None:
        data = _load(Source, "source", row)
        if data["name"] not in self.sources:
            s = Source(**data)
            self.db.add(s)
            self.db.flush()
            self.sources[s.name] = s
            self.stats["sources_created"] += 1

    def company(self, row: dict) -> None:
        from . import services

        data = _load(Company, "company", row)
        existing = self.index.find(data["name"], data.get("website"))
        if existing is None:
            c = Company(**data, slug=services.slugify(self.db, data["name"]))
            self.db.add(c)
            self.db.flush()
            self.index.add(c)
            self.companies[row["key"]] = c.id
            self.stats["companies_created"] += 1
            return
        self.companies[row["key"]] = existing.id
        changed = _fill(existing, data, skip={"created_at", *FUNDING_FIELDS})
        theirs = data.get("funding_announced_on")
        if theirs and (existing.funding_announced_on is None or theirs > existing.funding_announced_on):
            for k in FUNDING_FIELDS:  # levée plus récente : elle remplace l'ancienne
                if not _blank(data.get(k)):
                    setattr(existing, k, data[k])
            changed = True
        self.stats["companies_completed"] += changed

    def _classification(self, data: dict) -> dict:
        if data.get("role_family") and data["role_family"] not in self.families:
            data = {**data, "role_family": None, "classified_at": None}  # liste fermée différente : à reclasser
        return data

    def job(self, row: dict) -> None:
        company_id = self.companies.get(row["company"])
        if company_id is None:
            self.stats["jobs_skipped"] += 1
            return
        data = self._classification(_load(Job, "job", row))
        source = self.sources.get(row.get("source_name"))
        skills = [s for s in row.get("skills") or [] if s in self.skills]
        key = normalize_url(data.get("url"))
        existing_id = (self.jobs_by_url.get(key) if key
                       else self.jobs_without_url.get((company_id, title_key(data["title"]))))
        if existing_id is None:
            derived = {k: data.pop(k, None) for k in DERIVED}
            job = Job(company_id=company_id, source_id=source.id if source else None, **data)
            for k, v in derived.items():
                setattr(job, k, v)
            job.embedding = _unvector(row.get("vector"))
            if job.embedding is None:
                job.embedded_at = None
            self.db.add(job)
            self.db.flush()
            self.db.add_all(JobSkill(job_id=job.id, skill_id=s) for s in skills)
            if key:
                self.jobs_by_url[key] = job.id
            self.stats["jobs_created"] += 1
        else:
            self._complete(existing_id, data, row, skills)
        self._flush()

    def _complete(self, job_id: int, data: dict, row: dict, skills: list[str]) -> None:
        job = self.db.scalar(select(Job).options(undefer(Job.embedding)).where(Job.id == job_id))
        same_text = all((getattr(job, k) or None) == (data.get(k) or None) for k in SAME_TEXT)
        changed = _fill(job, data, skip={"created_at", *DERIVED, *CLASSIFICATION, *SAME_TEXT, "closed_at"})
        if same_text and job.embedded_at is None and row.get("vector") and data.get("embedded_at"):
            job.embedding = _unvector(row["vector"])
            job.embedded_at = data["embedded_at"]
            changed = True
        if same_text and job.classified_at is None and data.get("classified_at"):
            for k in (*CLASSIFICATION, "classified_at", "taxonomy_version"):
                setattr(job, k, data.get(k))
            known = set(self.db.scalars(select(JobSkill.skill_id).where(JobSkill.job_id == job.id)))
            self.db.add_all(JobSkill(job_id=job.id, skill_id=s) for s in skills if s not in known)
            changed = True
        self.stats["jobs_completed"] += changed

    def run(self, row: dict) -> None:
        details = dict(row.get("details") or {})
        if row["kind"] == "levees":  # liens déjà lus : ceux de la base gardés en plus de ceux du fichier
            from .funding_news import seen_links

            details["links"] = sorted(set(details.get("links") or []) | set(seen_links(self.db) or []))
        moment = _columns(SearchRun)["started_at"]
        self.db.add(SearchRun(kind=row["kind"], status="termine", started_at=_decode(moment, row["started_at"]),
                              finished_at=_decode(moment, row.get("finished_at")),
                              summary=row.get("summary"), details=details, jobs_seen=0, jobs_added=0,
                              jobs_duplicates=0, jobs_closed=0, companies_checked=0, sources_added=0))
        self.stats["runs"] += 1


def download(url: str) -> Path:
    """Fichier distant (lien signé) copié dans un fichier temporaire, en flux : le lien n'est jamais journalisé."""
    import tempfile

    import httpx

    dest = Path(tempfile.gettempdir()) / "catalogue.jsonl.gz"
    with httpx.stream("GET", url, timeout=120, follow_redirects=True) as r, dest.open("wb") as f:
        if r.status_code != 200:  # pas raise_for_status : son message contiendrait le lien signé
            raise RuntimeError(f"Téléchargement du catalogue refusé : HTTP {r.status_code}")
        for chunk in r.iter_bytes(1 << 20):
            f.write(chunk)
    log.info("Catalogue téléchargé : %s Mo", round(dest.stat().st_size / 1e6, 1), extra={"step": "catalogue_import"})
    return dest


def read(path: str | Path) -> Iterator[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def import_file(db: Session, path: str | Path, dry_run: bool = False) -> dict:
    """Fusionne le fichier dans la base. Une seule transaction : en cas d'erreur, rien n'est enregistré."""
    importer = Importer(db)
    handlers = {"source": importer.source, "company": importer.company, "job": importer.job, "run": importer.run}
    try:
        for n, rec in enumerate(read(path), 1):
            handlers[rec["t"]](rec)
            if n % 5000 == 0:
                log.info("Catalogue : %s lignes lues", n, extra={"step": "catalogue_import", **importer.stats})
        importer._flush(force=True)
    except Exception:
        db.rollback()
        raise
    if dry_run:
        db.rollback()
    else:
        db.commit()
    return importer.stats
