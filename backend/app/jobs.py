"""Traitements de fond hors de l'API : `python -m app.jobs <commande>` (jobs Container Apps en production).

  daily              collecte sur les ATS (lecture réseau en parallèle), embeddings des nouvelles offres,
                     classement sur la liste fermée (CLASSIFY_MAX_PER_RUN offres, le reste en tâche classify_jobs),
                     import YC et boards des fonds (vc_boards.py) hebdomadaires, levées de la presse (funding_news.py), une tâche match_user par utilisateur (Pro d'abord) traitée par les
                     workers en parallèle et par ce job (drain), récapitulatifs par e-mail (digest.py) une fois les
                     évaluations finies, puis rafraîchissement des agrégats du marché. Ping HEALTHCHECK_DAILY_URL (healthchecks.io) à la fin s'il est défini, /fail sinon.
  worker             traite la file de tâches (table tasks) jusqu'à ce qu'elle soit vide, ou --max-seconds.
  migrate            alembic upgrade head (lancé par la CI avant chaque mise à jour de l'API).
  taxonomy           charge la liste fermée (taxonomy.py) dans les tables de référence.
  classify [--all]   classe les offres en attente, par lots, jusqu'au bout ou au quota Gemini ; --all : reclasse
                     tout le stock (premier déploiement, changement de la liste).
  restore-check      test de restauration : vérifie EN LECTURE SEULE la base restaurée sur RESTORE_HOST (schéma,
                     tables, fraîcheur ; voir restore_check.py et .github/workflows/restore-test.yml).

Code de retour : 0 si succès, 1 sinon (le job Container Apps est alors réessayé selon sa configuration).
"""

import argparse
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from . import logs

log = logging.getLogger("mire.jobs")

BACKEND_DIR = Path(__file__).resolve().parents[1]  # contient alembic.ini


CLASSIFY_RETRY_DELAY = timedelta(minutes=30)  # classement interrompu (quota Gemini) : reprise plus tard
DRAIN_KINDS = ("match_user", "assess_user")


def drain(llm=None, budget_s: float = 2400, session_factory=None, poll_s: float = 15) -> dict:
    """Traite la file dans ce processus jusqu'à ce qu'il ne reste plus de présélection / évaluation DUE ni en
    cours ailleurs (autres workers), ou jusqu'au budget. Une tâche remise en file avec délai (échec Gemini)
    n'est pas attendue : les workers la reprendront.

    llm : modèle imposé aux handlers pendant ce passage (tests, ou client déjà construit par daily)."""
    import time

    from sqlalchemy import func, or_, select

    from . import task_handlers, tasks
    from .models import Task

    if session_factory is None:
        from .db import SessionLocal as session_factory
    deadline = time.monotonic() + budget_s
    stats = {"done": 0, "failed": 0}
    token = task_handlers.LLM_OVERRIDE.set(llm) if llm is not None else None
    try:
        while time.monotonic() < deadline:
            done = tasks.run_worker(until_empty=True, max_seconds=deadline - time.monotonic(),
                                    session_factory=session_factory)
            stats["done"] += done["done"]
            stats["failed"] += done["failed"]
            with session_factory() as db:
                # « running » depuis plus de STALE_AFTER : worker tué, remise en file par requeue_stale
                busy = db.scalar(select(func.count(Task.id)).where(Task.kind.in_(DRAIN_KINDS), or_(
                    (Task.status == "running") & (Task.locked_at >= tasks.now() - tasks.STALE_AFTER),
                    (Task.status == "queued") & (Task.run_after <= tasks.now()))))
            if not busy:
                break
            time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
    finally:
        if token is not None:
            task_handlers.LLM_OVERRIDE.reset(token)
    return stats


def daily(db: Session, llm=None, fetch=None, embedder=None) -> dict:
    """Enchaînement quotidien. Lève une exception si la collecte ou les embeddings échouent ; une erreur Gemini
    pour un utilisateur est consignée et son évaluation remise en file (le worker la reprendra)."""
    from . import (
        account,
        ats,
        classify,
        collector,
        embeddings,
        matching,
        tasks,
        taxonomy,
    )
    from .llm import get_llm

    llm = llm if llm is not None else get_llm()
    # Durée de conservation (politique de confidentialité) : comptes inactifs depuis 3 ans supprimés
    purged = account.purge_inactive(db)
    if purged:
        log.info("Comptes inactifs supprimés : %s", purged, extra={"step": "purge", "count": purged})
    from . import trial

    purged_leads = trial.purge_old_leads(db)  # essais gratuits (liens LinkedIn) : 12 mois
    if purged_leads:
        log.info("Essais gratuits supprimés : %s", purged_leads, extra={"step": "purge", "count": purged_leads})
    run = collector.collect_all(db, fetch=fetch or ats.fetch_postings)
    log.info("%s", run.summary, extra={"step": "collect", "jobs_added": run.jobs_added, "jobs_closed": run.jobs_closed})
    embedded = embeddings.embed_pending_jobs(db, embedder)
    log.info("Embeddings : %s offres", embedded, extra={"step": "embed_jobs", "count": embedded})
    # Classement sur la liste fermée : plafonné par passage, le reste en tâche de fond (file)
    taxonomy.sync(db)
    db.commit()
    classified = classify.classify_pending_jobs(db, llm)
    if classified["remaining"]:
        tasks.enqueue(db, "classify_jobs", dedup_key="classify_jobs",
                      delay=CLASSIFY_RETRY_DELAY if classified["stopped"] else None)

    summary = {"collect": run.summary, "embedded": embedded, "classified": classified["classified"], "users": 0,
               "evaluated": 0, "errors": 0}
    # Import des entreprises YC récentes (sans LLM), une fois par semaine
    from . import yc

    if yc.due(db):
        tasks.enqueue(db, "import_yc", dedup_key="import_yc")
    # Entreprises financées qui recrutent, lues sur les job boards des fonds (Getro), une fois par semaine
    from . import vc_boards

    if vc_boards.due(db):
        tasks.enqueue(db, "import_vc_boards", dedup_key="import_vc_boards")
    # Levées annoncées dans la presse (flux RSS, extraction Gemini), chaque jour
    from . import funding_news

    if funding_news.due(db):
        tasks.enqueue(db, "import_funding_news", dedup_key="import_funding_news")

    # Pertinence : UNE tâche par utilisateur (présélection puis évaluation Gemini), Pro d'abord. Les workers
    # (KEDA, plusieurs en parallèle) les prennent ; ce job en traite aussi, puis attend la fin des autres avant
    # les récapitulatifs. Le nombre d'utilisateurs ne fait donc pas grossir la durée de ce job.
    from datetime import UTC, datetime

    from sqlalchemy import func, select

    from .models import JobAssessment

    started = datetime.now(UTC)
    for user, _scope in matching.users_by_priority(db):  # Pro d'abord : la file est servie dans l'ordre
        summary["users"] += 1
        tasks.enqueue(db, "match_user", {"user_id": user.id, "no_delay": True}, dedup_key=f"match_user:{user.id}")
    db.commit()
    drained = drain(llm=llm, budget_s=float(os.environ.get("DAILY_DRAIN_S", "2400")))
    summary["errors"] = drained["failed"]
    summary["evaluated"] = db.scalar(select(func.count(JobAssessment.id)).where(
        JobAssessment.assessed_at >= started, JobAssessment.model.not_in(("regles", "manuel")))) or 0
    log.info("Évaluations du jour : %s", drained, extra={"step": "assess", **drained})
    # Récapitulatif des nouvelles offres par e-mail (après l'évaluation : les offres du jour sont notées) ; une
    # panne d'envoi ne fait jamais échouer le passage quotidien
    from . import digest

    try:
        summary["digest"] = digest.send_digests(db)
        log.info("Récapitulatifs : %s", summary["digest"], extra={"step": "digest", **summary["digest"]})
    except Exception as exc:
        db.rollback()
        log.warning("Récapitulatifs indisponibles : %s", type(exc).__name__, extra={"step": "digest"})
    # Agrégats du marché (page Analytics, baromètre) : vue matérialisée rafraîchie une fois par jour
    from . import market

    market.refresh_facts(db)
    # Santé du moteur : une ligne par alerte (niveau warning : à surveiller dans Log Analytics)
    from .engine_health import engine_health

    try:
        health = engine_health(db)
    except Exception as exc:  # lecture seule : ne fait jamais échouer le passage quotidien
        db.rollback()
        log.warning("Santé du moteur indisponible : %s", exc)
        health = {"alertes": []}
    summary["alerts"] = health["alertes"]
    for alert in health["alertes"]:
        log.warning("Alerte moteur : %s", alert, extra={"step": "engine_health"})
    log.info("Daily terminé", extra={"step": "daily", **{k: v for k, v in summary.items() if k != "collect"}})
    return summary


def ping_healthcheck(ok: bool) -> None:
    """Ping healthchecks.io (URL secrète : jamais journalisée). Valeur vide ou autre qu'une URL (ex. « off ») :
    pas de ping."""
    url = os.environ.get("HEALTHCHECK_DAILY_URL", "").strip().rstrip("/")
    if not url.startswith(("https://", "http://")):
        return
    import httpx

    from .net import TLS_CONTEXT

    try:
        httpx.get(url if ok else f"{url}/fail", timeout=10, verify=TLS_CONTEXT)
    except httpx.HTTPError as exc:
        log.warning("Ping healthcheck impossible : %s", type(exc).__name__)


def cmd_daily() -> int:
    from .db import SessionLocal

    ok = False
    try:
        with SessionLocal() as db:
            daily(db)
        ok = True
    except Exception:
        log.exception("Daily en échec")
    ping_healthcheck(ok)
    return 0 if ok else 1


def cmd_worker(max_seconds: float | None) -> int:
    from . import tasks

    stats = tasks.run_worker(until_empty=True, max_seconds=max_seconds)
    log.info("Worker terminé : %s", stats, extra=stats)
    return 0


def cmd_taxonomy() -> int:
    from . import taxonomy
    from .db import SessionLocal

    with SessionLocal() as db:
        counts = taxonomy.sync(db)
        db.commit()
    log.info("Liste fermée chargée (version %s) : %s", taxonomy.TAXONOMY_VERSION, counts, extra=counts)
    return 0


def cmd_classify(reclassify_all: bool) -> int:
    """Classe tout ce qui est en attente, lot par lot ; s'arrête proprement sur quota (reprise au prochain
    passage : les offres restantes sont toujours « en attente »)."""
    from . import classify, taxonomy
    from .db import SessionLocal
    from .llm import get_llm

    llm = get_llm()
    total = {"classified": 0, "llm_calls": 0, "autre": 0}
    with SessionLocal() as db:
        taxonomy.sync(db)
        db.commit()
        if reclassify_all:
            log.info("Reclassement complet : %s offres remises en attente", classify.reset_all(db))
        while True:
            stats = classify.classify_pending_jobs(db, llm)
            for k in total:
                total[k] += stats[k]
            if stats["stopped"] or not stats["remaining"] or not stats["classified"]:
                break
        from . import market

        market.refresh_facts(db)  # les analytics voient tout de suite le nouveau classement
    log.info("Classement terminé : %s", total, extra={**total, "remaining": stats["remaining"],
                                                      "stopped": stats["stopped"]})
    return 0


def cmd_restore_check() -> int:
    from . import restore_check

    try:
        result = restore_check.run()
    except Exception as exc:  # serveur injoignable, identifiants refusés…
        # Message du pilote (hôte, cause) : jamais le mot de passe
        log.error("Test de restauration en échec : %s : %s", type(exc).__name__, str(exc)[:300],
                  extra={"step": "restore_check"})
        return 1
    extra = {"step": "restore_check", **{k: v for k, v in result.items() if k != "ok"}}
    if result["ok"]:
        log.info("Restauration vérifiée", extra=extra)
        return 0
    log.error("Restauration incorrecte : %s", " ; ".join(result["problemes"]), extra=extra)
    return 1


def cmd_migrate() -> int:
    from alembic.config import main as alembic_main

    os.chdir(BACKEND_DIR)
    alembic_main(argv=["-c", str(BACKEND_DIR / "alembic.ini"), "upgrade", "head"])
    log.info("Migrations appliquées")
    return 0


def main(argv: list[str] | None = None) -> int:
    logs.configure()
    parser = argparse.ArgumentParser(prog="python -m app.jobs", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("daily", help="collecte, embeddings, présélection et évaluation")
    worker = sub.add_parser("worker", help="traite la file de tâches jusqu'à ce qu'elle soit vide")
    worker.add_argument("--max-seconds", type=float, default=None, help="budget de temps (défaut : illimité)")
    sub.add_parser("migrate", help="alembic upgrade head")
    sub.add_parser("taxonomy", help="charge la liste fermée dans les tables de référence")
    cls = sub.add_parser("classify", help="classe les offres en attente sur la liste fermée")
    cls.add_argument("--all", action="store_true", help="reclasse tout le stock")
    sub.add_parser("restore-check", help="vérifie une base restaurée (RESTORE_HOST), en lecture seule")
    sub.add_parser("yc", help="importe les entreprises YC récentes qui recrutent")
    vcb = sub.add_parser("vc-boards", help="importe les entreprises des job boards des fonds (Getro)")
    vcb.add_argument("--complet", action="store_true", help="relit toutes les entreprises (pas seulement les nouvelles)")
    sub.add_parser("couverture", help="entreprises du jeu de contrôle trouvées seules par la découverte")
    lev = sub.add_parser("levees", help="importe les levées annoncées dans la presse (flux RSS + Gemini)")
    lev.add_argument("--pages", type=int, default=None, help="pages d'archives par flux")
    exp = sub.add_parser("export-catalogue", help="écrit entreprises, offres et sources dans un fichier (sans comptes)")
    exp.add_argument("path")
    imp = sub.add_parser("import-catalogue", help="fusionne un fichier export-catalogue dans la base")
    # Fichier ou lien https (job ponctuel en production : lien signé passé en secret, voir docs/deploiement-azure.md)
    imp.add_argument("path", nargs="?", default=os.environ.get("CATALOGUE_URL"),
                     help="fichier ou lien https (défaut : variable CATALOGUE_URL)")
    imp.add_argument("--essai", action="store_true", help="compte ce qui serait fait, sans rien enregistrer")
    args = parser.parse_args(argv)
    if args.command in ("export-catalogue", "import-catalogue"):
        from . import catalogue
        from .db import SessionLocal

        with SessionLocal() as db:
            if args.command == "export-catalogue":
                log.info("Catalogue exporté : %s", catalogue.export(db, args.path))
            else:
                if not args.path:
                    parser.error("import-catalogue : fichier, lien ou CATALOGUE_URL")
                path = catalogue.download(args.path) if args.path.startswith("https://") else args.path
                stats = catalogue.import_file(db, path, dry_run=args.essai)
                log.info("Catalogue importé%s : %s", " (essai, rien d'enregistré)" if args.essai else "", stats)
        return 0
    if args.command == "yc":
        from . import yc
        from .db import SessionLocal

        with SessionLocal() as db:
            log.info("Import YC : %s", yc.import_recent(db))
        return 0
    if args.command == "levees":
        from . import funding_news
        from .db import SessionLocal
        from .llm import get_llm

        with SessionLocal() as db:
            log.info("Levées : %s", funding_news.import_news(db, get_llm(), pages=args.pages))
        return 0
    if args.command == "couverture":
        from . import coverage
        from .db import SessionLocal

        with SessionLocal() as db:
            print(coverage.render(coverage.report(db)))
        return 0
    if args.command == "vc-boards":
        from . import vc_boards
        from .db import SessionLocal

        with SessionLocal() as db:
            log.info("Boards des fonds : %s", vc_boards.import_boards(db, full=args.complet))
        return 0
    if args.command == "daily":
        return cmd_daily()
    if args.command == "worker":
        return cmd_worker(args.max_seconds)
    if args.command == "taxonomy":
        return cmd_taxonomy()
    if args.command == "classify":
        return cmd_classify(args.all)
    if args.command == "restore-check":
        return cmd_restore_check()
    return cmd_migrate()


if __name__ == "__main__":
    sys.exit(main())
