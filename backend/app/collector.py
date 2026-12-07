"""Collecte quotidienne des offres (processus 2), faite par Mire lui-même, sans LLM.

Pour chaque entreprise du référentiel :
1. ATS inconnu : détection automatique (URL carrières / site, identifiants probables), au plus une fois par
   semaine par entreprise ;
2. ATS lisible (Ashby, Lever, Greenhouse, Recruitee, Teamtailor, page « Jobs » YC) : lecture de la liste
   actuelle des offres (YC : description lue offre par offre, pour les nouvelles seulement) ;
   offres connues -> ouverture vérifiée (et champs vides complétés), absentes -> fermées ;
   nouvelles offres -> ajoutées avec leur description complète, QUELLE QUE SOIT leur date de publication (une
   offre encore listée par l'ATS est ouverte : une offre publiée il y a 4 mois peut toujours recruter) ; doublons :
   jamais recréés.
Chaque collecte est un passage (search_runs, kind « collecte ») ; les nouvelles offres sont ensuite évaluées
pour chaque utilisateur par la tâche de fond (processus 3).

Planification :
- production : job Container Apps « mire-daily » (cron, `python -m app.jobs daily`) ;
- local (RUN_BACKGROUND_THREADS) : DailyCollector, tous les jours à COLLECT_TIME (heure de Paris, défaut 06:30),
  avec rattrapage au démarrage si la dernière collecte date de plus de 20 h ; il met une tâche « collect » en
  file (tasks.py), comme le bouton « Collecter maintenant ». Désactivable : COLLECTOR=false.
"""

import logging
import os
import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ats
from .models import Company, Job, SearchRun
from .services import find_duplicate

log = logging.getLogger("mire.collector")

PROBE_EVERY = timedelta(days=7)
# Lecture des ATS en parallèle (réseau seulement ; les écritures en base restent séquentielles), par paquets de
# COLLECT_CHUNK entreprises : la mémoire reste bornée (une liste d'offres porte les descriptions complètes)
COLLECT_CONCURRENCY = int(os.environ.get("COLLECT_CONCURRENCY", "8"))
COLLECT_CHUNK = 64


def needs_detection(company: Company, now: datetime) -> bool:
    """ATS à détecter : inconnu ou sans identifiant, pas un ATS illisible connu, pas déjà tenté cette semaine."""
    if company.ats in ats.SUPPORTED and company.ats_slug:
        return False
    if company.ats and company.ats not in ats.SUPPORTED:
        return False
    probed = company.ats_probed_at
    if probed is not None and probed.tzinfo is None:
        probed = probed.replace(tzinfo=UTC)
    return probed is None or now - probed >= PROBE_EVERY


def known_ids(db: Session, companies: list[Company]) -> dict[int, set[str]]:
    """ats_job_id des offres déjà connues, par entreprise (pour ne chercher que les descriptions des nouvelles)."""
    out: dict[int, set[str]] = {c.id: set() for c in companies}
    rows = db.execute(select(Job.company_id, Job.ats_job_id).where(
        Job.company_id.in_(list(out)), Job.ats_job_id.is_not(None)))
    for company_id, ats_job_id in rows:
        out[company_id].add(ats_job_id)
    return out


def prefetch(companies: list[Company], fetch, detect, workers: int, now: datetime,
             known: dict[int, set[str]] | None = None, complete=ats.complete_postings):
    """Détection et lecture des ATS d'un paquet d'entreprises, en parallèle, SANS accès à la base.

    Les descriptions données offre par offre (YC) sont aussi lues ici, pour les offres hors `known`.
    Retourne (fetch, detect) qui servent ces résultats, puis retombent sur les vrais en cas d'absence."""
    from types import SimpleNamespace

    boards: dict[tuple[str, str], object] = {}
    detections: dict[int, tuple[str, str] | None] = {}
    # Copie des champs lus par les fils : ils ne touchent jamais aux objets de la session (chargement paresseux)
    fields = ("id", "name", "website", "careers_url", "ats", "ats_slug", "ats_probed_at")
    snapshots = [SimpleNamespace(**{f: getattr(c, f) for f in fields}) for c in companies]

    def work(company) -> None:
        try:
            target = (company.ats, company.ats_slug) if company.ats in ats.SUPPORTED and company.ats_slug else None
            if target is None and needs_detection(company, now):
                detections[company.id] = target = detect(company, fetch)
            if target is not None and target not in boards:
                try:
                    boards[target] = postings = fetch(*target)
                except ats.ATSError as exc:
                    boards[target] = exc
                else:
                    complete(target[0], postings, (known or {}).get(company.id, set()))
        except Exception as exc:  # noqa: BLE001  (refait en séquentiel, où l'erreur est consignée)
            log.info("Lecture anticipée %s : %s", company.name, exc)

    if workers <= 1:
        for snapshot in snapshots:
            work(snapshot)
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mire-collect") as pool:
            list(pool.map(work, snapshots))

    def cached_fetch(ats_name: str, slug: str):
        value = boards.get((ats_name, slug))
        if value is None:
            return fetch(ats_name, slug)
        if isinstance(value, Exception):
            raise value
        return value

    def cached_detect(company: Company, _fetch=None):
        return detections[company.id] if company.id in detections else detect(company, cached_fetch)

    return cached_fetch, cached_detect


def posting_to_job(company: Company, p: ats.Posting, now: datetime) -> Job:
    return Job(
        company_id=company.id, title=p.title[:200], url=(p.url or "")[:1000] or None,
        location=(p.location or "")[:200] or None, ats_job_id=p.ats_job_id, published_on=p.published_on,
        summary=p.description, work_mode=p.work_mode, salary=(p.salary or "")[:200] or None,
        category=(p.department or "")[:200] or None, verified_open_at=now, source=f"ATS {company.ats}",
    )


def collect_company(db: Session, company: Company, fetch=ats.fetch_postings, detect=ats.detect_ats,
                    now: datetime | None = None, complete=ats.complete_postings) -> dict:
    """Collecte les offres d'une entreprise. Retourne des compteurs (sans commit final).

    YC : une nouvelle offre dont la description n'a pas pu être lue est reportée au passage suivant (une offre
    sans description serait mal évaluée)."""
    now = now or datetime.now(UTC)
    stats = {"company_id": company.id, "detected": None, "added": [], "closed": 0, "verified": 0,
             "duplicates": 0, "deferred": 0, "error": None}
    if company.ats not in ats.SUPPORTED or not company.ats_slug:
        if company.ats and company.ats not in ats.SUPPORTED:
            stats["error"] = f"ATS {company.ats} : lecture automatique impossible"
            return stats
        if not needs_detection(company, now):
            stats["error"] = "ATS inconnu (détection déjà tentée cette semaine)"
            return stats
        company.ats_probed_at = now
        found = detect(company, fetch)
        if not found:
            stats["error"] = "ATS introuvable automatiquement"
            return stats
        company.ats, company.ats_slug = found
        stats["detected"] = f"{found[0]}/{found[1]}"
    result = ats.check_company(db, company, fetch)
    if result.error:
        stats["error"] = result.error
        if result.board_gone and not stats["detected"]:
            # Ancien tableau disparu (ex. Mistral a quitté Lever) : ATS oublié, redétecté au prochain passage
            log.info("%s : tableau %s/%s introuvable, ATS à redétecter", company.name, company.ats, company.ats_slug)
            company.ats = company.ats_slug = company.ats_probed_at = None
            stats["error"] += " (ATS à redétecter)"
        return stats
    stats["closed"], stats["verified"] = len(result.closed), len(result.verified)
    new = []
    for p in result.new_postings:
        if find_duplicate(db, company.id, p.title, p.url):
            stats["duplicates"] += 1
        else:
            new.append(p)
    complete(company.ats, new)  # déjà fait pendant la lecture anticipée : ne relit que ce qui manque
    for p in new:
        if company.ats == "yc" and p.description is None:
            stats["deferred"] += 1
            continue
        job = posting_to_job(company, p, now)
        db.add(job)
        db.flush()
        stats["added"].append(job.id)
    return stats


def mark_interrupted(db: Session, older_than: timedelta = timedelta()) -> None:
    """Collectes restées « en cours » (processus arrêté pendant le passage) : marquées en échec (sans commit)."""
    limit = datetime.now(UTC) - older_than
    for run in db.scalars(select(SearchRun).where(SearchRun.kind == "collecte", SearchRun.status == "en_cours")):
        started = run.started_at if run.started_at is None or run.started_at.tzinfo else run.started_at.replace(tzinfo=UTC)
        if started is None or started <= limit:
            run.status, run.finished_at = "echec", datetime.now(UTC)
            run.summary = (run.summary or "") + "Collecte interrompue (redémarrage de Mire)."


def collect_all(db: Session, fetch=ats.fetch_postings, detect=ats.detect_ats,
                concurrency: int | None = None, complete=ats.complete_postings) -> SearchRun:
    """Collecte pour tout le référentiel ; enregistre et retourne le passage.

    Par paquets : lecture réseau des ATS en parallèle (prefetch), puis écritures en base une entreprise après
    l'autre (une session SQLAlchemy ne se partage pas entre fils)."""
    workers = COLLECT_CONCURRENCY if concurrency is None else concurrency
    mark_interrupted(db, older_than=timedelta(hours=2))  # job ou worker arrêté en cours de collecte
    run = SearchRun(kind="collecte", status="en_cours", details={}, jobs_seen=0, jobs_added=0, jobs_duplicates=0,
                    jobs_closed=0, companies_checked=0, sources_added=0)
    db.add(run)
    db.commit()
    added: list[int] = []
    errors: list[str] = []
    detected: list[str] = []
    try:
        companies = db.scalars(select(Company).order_by(Company.name)).all()
        chunk_fetch = chunk_detect = None
        for i, company in enumerate(companies):
            if i % COLLECT_CHUNK == 0:
                chunk = companies[i:i + COLLECT_CHUNK]
                chunk_fetch, chunk_detect = prefetch(chunk, fetch, detect, workers, datetime.now(UTC),
                                                     known_ids(db, chunk), complete)
            try:
                s = collect_company(db, company, chunk_fetch, chunk_detect, complete=complete)
                db.commit()
            except Exception as exc:  # une entreprise en échec ne bloque pas les autres
                db.rollback()
                log.warning("Collecte %s : %s", company.name, exc)
                errors.append(f"{company.name} : erreur inattendue")
                continue
            run.companies_checked += 1
            run.jobs_seen += s["verified"] + len(s["added"]) + s["duplicates"]
            run.jobs_added += len(s["added"])
            run.jobs_duplicates += s["duplicates"]
            run.jobs_closed += s["closed"]
            added += s["added"]
            if s["detected"]:
                detected.append(f"{company.name} : {s['detected']}")
            if s["error"]:
                errors.append(f"{company.name} : {s['error']}")
        run.status = "termine"
    except Exception as exc:
        run.status = "echec"
        errors.append(f"Collecte interrompue : {exc}")
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        run.details = {"jobs_added": added, "ats_detected": detected, "errors": errors}
        run.summary = (f"Collecte : {run.companies_checked} entreprises, {run.jobs_added} offres ajoutées, "
                       f"{run.jobs_closed} fermées" + (f", ATS détectés : {len(detected)}" if detected else "")
                       + (f", {len(errors)} entreprises sans lecture automatique" if errors else ""))
        db.commit()
    return run


# --- Planification -----------------------------------------------------------------------------


def enabled() -> bool:
    return os.environ.get("COLLECTOR", "true").lower() not in ("0", "false", "no")


def collect_time() -> str:
    """Heure de la collecte quotidienne (HH:MM, heure de Paris), affichée dans l'interface."""
    return os.environ.get("COLLECT_TIME", "06:30")


def _paris():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Europe/Paris")
    except Exception:  # base de fuseaux absente
        return UTC


def next_run_at(now: datetime, at: str) -> datetime:
    """Prochaine occurrence de l'heure `at` (HH:MM, heure de Paris), en UTC."""
    tz = _paris()
    hour, minute = (int(x) for x in at.split(":"))
    local = now.astimezone(tz)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(UTC)


class DailyCollector:
    """Planificateur local (thread) : met une tâche « collect » en file chaque jour à COLLECT_TIME."""

    def __init__(self, session_factory, at: str | None = None):
        self.session_factory = session_factory
        self.at = at or collect_time()
        self.event = threading.Event()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="mire-collector", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.event.set()

    def _due_at_startup(self) -> bool:
        with self.session_factory() as db:
            mark_interrupted(db)  # redémarrage pendant le passage
            db.commit()
            last = db.scalar(select(SearchRun.started_at).where(SearchRun.kind == "collecte", SearchRun.status == "termine")
                             .order_by(SearchRun.id.desc()).limit(1))
        if last is None:
            return True
        last = last if last.tzinfo else last.replace(tzinfo=UTC)
        return datetime.now(UTC) - last > timedelta(hours=20)

    def run_now(self) -> None:
        from . import tasks

        try:
            with self.session_factory() as db:
                tasks.enqueue(db, "collect", dedup_key="collect")
        except Exception as exc:
            log.warning("Collecte non planifiée : %s", exc)

    def _loop(self) -> None:
        if self._due_at_startup():  # PC éteint à l'heure prévue : rattrapage
            self.run_now()
        while not self.stop_event.is_set():
            wait = (next_run_at(datetime.now(UTC), self.at) - datetime.now(UTC)).total_seconds()
            self.event.wait(max(1.0, wait))
            self.event.clear()
            if self.stop_event.is_set():
                return
            self.run_now()


collector: DailyCollector | None = None
