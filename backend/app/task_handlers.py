"""Handlers des tâches de fond (voir tasks.py). Chaque handler reçoit (db, payload) ; une exception = échec
(nouvel essai avec délai). Importé par tasks.run_worker, jamais par l'API au démarrage.

collect        collecte sur les ATS (collector.collect_all), puis embed_jobs
check_company  collecte d'une seule entreprise {company_id} (ex. ATS renseigné par l'agent), puis embed_jobs
embed_jobs     embeddings des offres nouvelles ou modifiées, puis match_user pour chaque utilisateur
match_user     présélection {user_id} (exclusions dures + similarité), puis assess_user
assess_user    évaluation Gemini {user_id, job_ids?, similarity?}
classify_jobs  classement sur la liste fermée des offres en attente (CLASSIFY_MAX_PER_RUN), relancée tant
               qu'il en reste ; sur quota Gemini, reprise 30 min plus tard
import_yc      entreprises YC récentes qui recrutent (yc.py), une fois par semaine (mise en file par daily)
import_vc_boards  entreprises des job boards Getro des fonds (vc_boards.py), une fois par semaine (idem)
import_funding_news  levées annoncées dans la presse (funding_news.py, Gemini), chaque jour (idem)
daily          enchaînement complet (comme `python -m app.jobs daily`)
fetch_apply_form  formulaire de candidature d'une offre {job_id, force?, application_id?} (apply_forms.py, GET
               publics), puis prepare_application si application_id est donné
prepare_application  candidature préparée {application_id} (application_prep.py) : réponses, CV adapté, lettre,
               puis leurs PDF
render_application_files  PDF du CV et de la lettre {application_id} (pdf.py, WeasyPrint : image worker)
"""

import logging
from contextvars import ContextVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import assessments, collector, matching, tasks
from .llm import get_llm
from .models import Company, User

log = logging.getLogger("mire.tasks")

# Modèle imposé pendant un passage (jobs.drain : client déjà construit par daily, ou modèle de test)
LLM_OVERRIDE: ContextVar = ContextVar("llm_override", default=None)


def _llm():
    return LLM_OVERRIDE.get() or get_llm()


@tasks.handler("collect")
def collect(db: Session, payload: dict) -> None:
    run = collector.collect_all(db)
    log.info("%s", run.summary)
    if run.jobs_added or run.jobs_closed:
        tasks.jobs_changed(db)
    else:
        from . import classify

        if classify.count_pending(db):  # stock pas encore classé (ex. après une migration de la liste)
            tasks.enqueue(db, "classify_jobs", dedup_key="classify_jobs")


@tasks.handler("check_company")
def check_company(db: Session, payload: dict) -> None:
    company = db.get(Company, int(payload["company_id"]))
    if company is None:
        return
    stats = collector.collect_company(db, company)
    db.commit()
    if stats["added"]:
        tasks.jobs_changed(db)


@tasks.handler("embed_jobs")
def embed_jobs(db: Session, payload: dict) -> None:
    from . import embeddings

    embeddings.embed_pending_jobs(db)
    matching.enqueue_matches(db)


@tasks.handler("match_user")
def match_user(db: Session, payload: dict) -> None:
    user = db.get(User, int(payload["user_id"]))
    if user is None:
        return
    candidates = matching.match_user(db, user)
    if assessments.assessor is not None:
        # En local, la tâche de fond historique évalue toutes les offres en attente : on la réveille
        # (deux évaluations en parallèle pour le même utilisateur se marcheraient dessus)
        assessments.wake()
        return
    if candidates["job_ids"]:
        # no_delay : passage quotidien, où l'ordre de mise en file sert déjà les Pro d'abord
        scope = assessments.scope_of(db, user)
        free_later = scope.priority > 0 and not payload.get("no_delay")
        tasks.enqueue(db, "assess_user", {"user_id": user.id, **candidates},
                      delay=matching.FREE_DELAY if free_later else None)


@tasks.handler("assess_user")
def assess_user(db: Session, payload: dict) -> None:
    llm = _llm()
    user = db.get(User, int(payload["user_id"]))
    if llm is None or user is None:
        return
    if assessments.assessor is not None:
        assessments.wake()
        return
    if payload.get("job_ids") is None:
        stats = assessments.assess_within_plan(db, user, llm, matching.MATCH_TOP_K)
    else:
        stats = matching.assess_candidates(db, user, llm, payload)
    log.info("Évaluation utilisateur %s : %s", user.id, stats)


@tasks.handler("classify_jobs")
def classify_jobs(db: Session, payload: dict) -> None:
    from . import classify, taxonomy
    from .jobs import CLASSIFY_RETRY_DELAY

    # Liste fermée à jour d'abord : une famille ajoutée au code (déployé) depuis le dernier passage quotidien
    # violerait sinon la clé étrangère jobs.role_family, et tout le lot échouerait
    taxonomy.sync(db)
    db.commit()
    stats = classify.classify_pending_jobs(db, _llm())
    if stats["remaining"]:
        tasks.enqueue(db, "classify_jobs", dedup_key="classify_jobs",
                      delay=CLASSIFY_RETRY_DELAY if stats["stopped"] else None)
    elif stats["classified"]:
        # Tout est classé : faits du marché à jour (en local, il n'y a pas de job daily pour le faire)
        from . import market

        market.refresh_facts(db)


@tasks.handler("fetch_apply_form")
def fetch_apply_form(db: Session, payload: dict) -> None:
    from . import apply_forms
    from .models import ApplicationDraft, Job

    job = db.get(Job, int(payload["job_id"]))
    if job is None:
        return
    _form, usage = apply_forms.ensure_form(db, job, get_llm(), force=bool(payload.get("force")))
    app_id = payload.get("application_id")
    if app_id is None:
        return
    draft = db.scalar(select(ApplicationDraft).where(ApplicationDraft.application_id == int(app_id)))
    if draft is not None and usage:  # lecture du formulaire par Gemini : comptée dans le coût de la préparation
        draft.tokens_in = (draft.tokens_in or 0) + usage.get("tokens_in", 0)
        draft.tokens_out = (draft.tokens_out or 0) + usage.get("tokens_out", 0)
        db.commit()
    tasks.enqueue(db, "prepare_application", {"application_id": int(app_id)},
                  dedup_key=f"prepare_application:{app_id}")


@tasks.handler("prepare_application")
def prepare_application(db: Session, payload: dict) -> None:
    """Candidature préparée {application_id} : un appel Gemini (CV, lettre, questions), contrôle anti-invention."""
    from . import application_prep

    draft = application_prep.run(db, int(payload["application_id"]), get_llm())
    if draft is not None:
        render_application_files(db, payload)


@tasks.handler("render_application_files")
def render_application_files(db: Session, payload: dict) -> None:
    """PDF du CV et de la lettre {application_id} (après la préparation, ou une modification du texte)."""
    from . import application_prep, pdf

    app = application_prep.load_application(db, int(payload["application_id"]))
    if app is None or app.draft is None:
        return
    pdf.store_files(db, app, app.draft)
    db.commit()


@tasks.handler("import_yc")
def import_yc(db: Session, payload: dict) -> None:
    """Entreprises YC récentes qui recrutent (yc.py) ; Mire détecte ensuite leur ATS à la collecte."""
    from . import yc

    stats = yc.import_recent(db)
    log.info("Import YC : %s", stats, extra={"step": "import_yc", **stats})


@tasks.handler("import_vc_boards")
def import_vc_boards(db: Session, payload: dict) -> None:
    """Entreprises financées qui recrutent, lues sur les job boards Getro des fonds (vc_boards.py)."""
    from . import vc_boards

    stats = vc_boards.import_boards(db)
    log.info("Boards des fonds : %s", stats, extra={"step": "import_vc_boards", **stats})


@tasks.handler("import_funding_news")
def import_funding_news(db: Session, payload: dict) -> None:
    """Levées annoncées dans la presse (funding_news.py) : flux RSS, extraction Gemini."""
    from . import funding_news

    stats = funding_news.import_news(db, _llm())
    log.info("Levées : %s", stats, extra={"step": "import_funding_news", **stats})


@tasks.handler("daily")
def daily(db: Session, payload: dict) -> None:
    from . import jobs

    jobs.daily(db)
