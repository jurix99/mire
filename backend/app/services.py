"""Fonctions métier partagées par l'API (api.py) et les outils du chat (chat_tools.py).

Toutes les fonctions qui touchent aux process prennent l'utilisateur courant en paramètre
et ne lisent / modifient que ses données. Les erreurs sont des ServiceError (= HTTPException),
renvoyées telles quelles par l'API et transformées en message d'erreur par le chat.

Offre Free : job_out, company_out et application_out sont les SEULS endroits qui masquent les données réservées
au Pro (selon entitlements.access_for). L'API, le chat et les analytics passent tous par eux.
"""

import os
import re
import unicodedata
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, defer, selectinload

from . import entitlements, ranking
from .entitlements import FULL_ACCESS, Access, lock
from .models import (
    ACTIVE_STATUSES,
    TODO_STATUSES,
    CompanyFeedback,
    Application,
    ApplicationDraft,
    ApplicationEvent,
    Company,
    Job,
    JobAssessment,
    JobFeedback,
    ProcessStatus,
    User,
)
from .schemas import (
    ApplicationOut,
    ApplicationPatch,
    AssessmentOut,
    CompanyMini,
    CompanyOut,
    CriterionOut,
    DashboardOut,
    DashboardStats,
    JobIn,
    JobMini,
    JobOut,
    Locked,
    MatchOut,
    TopJob,
)


class ServiceError(HTTPException):
    """Erreur métier (introuvable, invalide…) avec un message lisible par l'utilisateur."""


# --- Helpers -----------------------------------------------------------------


def get_or_404[T](db: Session, model: type[T], obj_id: int) -> T:
    obj = db.get(model, obj_id)
    if obj is None:
        raise ServiceError(404, "Introuvable")
    return obj


def slugify(db: Session, name: str, exclude_id: int | None = None) -> str:
    base = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-") or "entreprise"
    slug, n = base, 2
    while True:
        existing = db.scalar(select(Company.id).where(Company.slug == slug))
        if existing is None or existing == exclude_id:
            return slug
        slug, n = f"{base}-{n}", n + 1


def user_apps(db: Session, user: User) -> dict[int, Application]:
    """Process de l'utilisateur, indexés par id de poste."""
    apps = db.scalars(
        select(Application)
        .where(Application.user_id == user.id)
        .options(selectinload(Application.job).selectinload(Job.company), selectinload(Application.events),
                 selectinload(Application.draft))
    )
    return {a.job_id: a for a in apps}


@dataclass
class AssessmentContext:
    """Évaluations de l'utilisateur + barème et version de son profil (pour construire les JobOut)."""

    assessments: dict[int, JobAssessment] = dc_field(default_factory=dict)
    weights: dict[str, float] = dc_field(default_factory=dict)
    labels: dict[str, str] = dc_field(default_factory=dict)  # libellés du barème (variante de notation en cours)
    version: int = 1
    access: Access = dc_field(default_factory=Access)  # ce que l'utilisateur peut voir (Free : masquage)
    feedback: dict[int, str] = dc_field(default_factory=dict)  # job_id -> dernier retour (like | dislike)
    drafts: dict[int, str] = dc_field(default_factory=dict)  # job_id -> statut de la candidature préparée
    ranker: ranking.Ranker | None = None  # classement pour l'utilisateur


def match_out(m: ranking.Match, access: Access) -> MatchOut:
    """En Free, la pertinence des éléments visibles sans ses explications (compétences, goûts : réservés au Pro)."""
    return MatchOut(score=m.value, reasons=m.reasons if access.full else [],
                    warnings=m.warnings if access.full else [])


def assessment_context(db: Session, user: User) -> AssessmentContext:
    from .profile import get_profile, profile_data

    profile = get_profile(db, user)
    rows = db.scalars(select(JobAssessment).where(JobAssessment.user_id == user.id))
    feedback = dict(db.execute(select(JobFeedback.job_id, JobFeedback.sentiment)
                               .where(JobFeedback.user_id == user.id).order_by(JobFeedback.id)).all())
    from .profile import criteria_labels

    drafts = dict(db.execute(select(Application.job_id, ApplicationDraft.status).join(
        ApplicationDraft, ApplicationDraft.application_id == Application.id).where(Application.user_id == user.id)).all())
    return AssessmentContext({a.job_id: a for a in rows}, profile_data(profile).scoring.weights, criteria_labels(),
                             profile.version, entitlements.access_for(db, user), feedback, drafts,
                             ranking.Ranker(db, user))


def assessment_out(a: JobAssessment, ctx: AssessmentContext, treated: bool = False) -> AssessmentOut:
    from .profile import CRITERIA

    labels = ctx.labels or {k: label for k, (label, _) in CRITERIA.items()}
    auto = float(a.score) if a.score is not None else None
    manual = float(a.manual_score) if a.manual_score is not None else None
    out = AssessmentOut(
        score=manual if manual is not None else auto, auto_score=auto, manual_score=manual,
        verdict=a.verdict, exclusion=a.exclusion, why=a.why,
        criteria=[CriterionOut(key=k, label=labels[k], points=float(a.criteria.get(k, 0)), max=w)
                  for k, w in ctx.weights.items() if a.criteria],
        skills_have=a.skills_have or [], skills_missing=a.skills_missing or [],
        # À réévaluer : même règle que assessments.jobs_to_assess (jamais si traitée ou note corrigée)
        stale=a.profile_version < ctx.version and not treated and a.manual_score is None,
        assessed_at=a.assessed_at,
    )
    if ctx.access.full:
        return out
    # Free : « pourquoi » et compétences toujours masqués ; note et barème seulement pour les mieux notées
    out.why, out.skills_have, out.skills_missing = lock(out.why), lock(out.skills_have), lock(out.skills_missing)
    if a.job_id not in ctx.access.top_ids:
        out.auto_score, out.criteria = lock(out.auto_score), lock(out.criteria)
        if manual is None:  # la note corrigée par l'utilisateur reste la sienne
            out.score = lock(out.score)
        if a.model != "regles":  # une exclusion par règle fixe (stage, entreprise exclue…) reste lisible
            out.exclusion = lock(out.exclusion)
    return out


def _locked_company_mini(company: Company) -> CompanyMini:
    return CompanyMini(id=None, name=lock(company.name), slug=None, domain=None)


def company_mini(company: Company, access: Access) -> CompanyMini:
    if access.company_is_locked(company.id):
        return _locked_company_mini(company)
    return CompanyMini.model_validate(company)


def _locked_job_out(job: Job, app: Application | None, brief: bool = False) -> JobOut:
    """Offre floutée (Free) : rien de réel sauf l'id, les dates et le statut posé par l'utilisateur.
    brief : sans description (listes)."""
    return JobOut(
        id=job.id, locked=True, title=lock(job.title), url=lock(job.url), location=None, category=None,
        seniority=None, stack=None, source=None, summary=None if brief else lock(job.summary or "x" * 600),
        salary=lock(job.salary),
        published_on=job.published_on, created_at=job.created_at, score=None, company=_locked_company_mini(job.company),
        status=app.status if app else ProcessStatus.nouveau, application_id=app.id if app else None,
        display_status=app.status.value if app else "nouveau",
    )


def job_out(job: Job, app: Application | None, ctx: AssessmentContext | None = None, brief: bool = False) -> JobOut:
    """brief : sans la description (listes : plusieurs Mo en moins)."""
    access = ctx.access if ctx else FULL_ACCESS
    if access.job_is_locked(job):
        return _locked_job_out(job, app, brief)
    out = JobOut.model_validate(job)
    if brief:
        out.summary = None
    if not access.full:
        out.company = company_mini(job.company, access)
        out.score = lock(out.score)  # ancienne note partagée : réservée au Pro
    if app is not None:
        out.status = app.status
        out.application_id = app.id
    out.city = ranking.city_of(job.location)
    if ctx:
        out.feedback = ctx.feedback.get(job.id)  # le plus récent l'emporte (dict construit par ordre d'id)
        out.draft_status = ctx.drafts.get(job.id)
        if ctx.ranker:
            m = ctx.ranker.match(job)
            out.match, out.hidden_reason = match_out(m, access), m.hidden
    a = ctx.assessments.get(job.id) if ctx else None
    if a is not None:
        out.assessment = assessment_out(a, ctx, treated=app is not None)
        out.score = out.assessment.score
    # Statut affiché : l'utilisateur a toujours le dernier mot (règle d'or)
    if app is not None:
        out.display_status = app.status.value
    elif job.closed_at is not None:
        out.display_status = "fermee"  # offre fermée, pas encore traitée par l'utilisateur
    else:
        out.display_status = a.verdict if a is not None else "nouveau"
    return out


# Champs d'entreprise réservés au Pro (toujours), et champs masqués en plus pour une entreprise entièrement floutée
COMPANY_PRO_FIELDS = ("funding_stage", "funding_amount_meur", "funding_announced_on", "investors", "headcount",
                      "ats", "ats_slug", "careers_url", "last_checked_at", "no_relevant_jobs_at")
COMPANY_LOCKED_FIELDS = ("name", "website", "city", "description", "logo_url")


def company_out(company: Company, jobs_count: int, access: Access, *, hide_identity: bool = False) -> CompanyOut:
    """jobs_count : offres visibles par l'utilisateur (voir jobs_count_by_company).

    hide_identity : entreprise entièrement floutée même si elle a des offres visibles (ex. « levées récentes »
    du tableau de bord : la sélection elle-même révèle qui a levé récemment).
    """
    out = CompanyOut.model_validate(company)
    out.jobs_count = jobs_count
    if access.full:
        return out
    for field in COMPANY_PRO_FIELDS:
        setattr(out, field, lock(getattr(out, field)))
    if hide_identity or access.company_is_locked(company.id):
        out.locked = True
        out.slug = out.domain = None
        for field in COMPANY_LOCKED_FIELDS:
            setattr(out, field, lock(getattr(out, field)))
        out.jobs_count = Locked(placeholder="3")
    return out


def ranked_companies(db: Session, user: User, companies: list[Company]) -> list[CompanyOut]:
    """Entreprises avec leur pertinence pour l'utilisateur, leurs meilleures offres et son retour (ordre inchangé ;
    une entreprise floutée en Free ne reçoit rien de tout cela)."""
    access = entitlements.access_for(db, user)
    counts = jobs_count_by_company(db, access)
    ranker = ranking.Ranker(db, user)
    wanted = {c.id for c in companies}
    jobs: dict[int, list[Job]] = {}
    # Sans la description des offres (le classement ne la lit pas) : des dizaines de Mo en moins
    query = select(Job).options(defer(Job.summary), selectinload(Job.company))
    if len(wanted) < 500:  # sinon toutes : plus rapide qu'un « IN » de milliers d'ids
        query = query.where(Job.company_id.in_(wanted or {-1}))
    for job in db.scalars(query):
        if job.company_id not in wanted:
            continue
        if not access.job_is_locked(job):
            jobs.setdefault(job.company_id, []).append(job)
    reactions = dict(db.execute(select(CompanyFeedback.company_id, CompanyFeedback.sentiment)
                                .where(CompanyFeedback.user_id == user.id)).all())
    out = []
    for company in companies:
        item = company_out(company, counts.get(company.id, 0), access)
        if not item.locked:
            m = ranker.company_match(company, [(j, ranker.match(j)) for j in jobs.get(company.id, [])])
            item.match, item.hidden_reason = match_out(m, access), m.hidden
            item.open_jobs = m.open_jobs
            item.top_jobs = [TopJob(id=j.id, title=j.title, city=ranking.city_of(j.location), score=jm.value)
                             for j, jm in m.top]
            item.reaction = reactions.get(company.id)
        out.append(item)
    return out


def jobs_count_by_company(db: Session, access: Access = FULL_ACCESS) -> dict[int, int]:
    """Nombre d'offres par entreprise ; en Free, seules les offres en clair sont comptées."""
    if access.full:
        rows = db.execute(select(Job.company_id, func.count(Job.id)).group_by(Job.company_id))
        return dict(rows.tuples().all())
    counts: dict[int, int] = {}
    for job_id, company_id in db.execute(select(Job.id, Job.company_id)):
        if job_id in access.visible_job_ids:
            counts[company_id] = counts.get(company_id, 0) + 1
    return counts


def application_out(app: Application, access: Access) -> ApplicationOut:
    """Process de l'utilisateur ; en Free, le poste et l'entreprise d'une offre floutée restent masqués."""
    from .followups import follow_up_state  # followups importe services

    out = ApplicationOut.model_validate(app)
    out.follow_up = follow_up_state(app)
    if access.full:
        return out
    if access.job_is_locked(app.job):
        out.job = JobMini(id=app.job.id, title=lock(app.job.title), url=lock(app.job.url), location=None)
        out.company = _locked_company_mini(app.job.company)
    else:
        out.company = company_mini(app.job.company, access)
    return out


def load_application(db: Session, app_id: int, user: User) -> Application:
    app = db.scalar(
        select(Application)
        .where(Application.id == app_id, Application.user_id == user.id)
        .options(selectinload(Application.job).selectinload(Job.company), selectinload(Application.events),
                 selectinload(Application.draft))
    )
    if app is None:
        raise ServiceError(404, "Process introuvable")
    return app


READY_MESSAGE = ("« Prête à envoyer » se pose depuis la page Candidature (bouton « Marquer prête à envoyer »), "
                 "une fois les champs obligatoires remplis.")


def check_manual_status(status: ProcessStatus | None) -> None:
    """Changement de statut générique (liste des postes, Mes process, assistant) : tous les statuts sauf « prete »,
    posé uniquement par l'action « Marquer prête à envoyer » (application_api.mark_ready), qui vérifie le formulaire."""
    if status == ProcessStatus.prete:
        raise ServiceError(400, READY_MESSAGE)


def apply_status(app: Application, status: ProcessStatus, note: str | None = None,
                 snapshot: dict | None = None) -> None:
    """Change le statut d'un process et l'historise dans application_events (snapshot : ce qui a été envoyé)."""
    if app.status == status:
        return
    app.events.append(ApplicationEvent(from_status=app.status, to_status=status, note=note, snapshot=snapshot))
    app.status = status
    if status == ProcessStatus.postule and app.applied_on is None:
        app.applied_on = date.today()


# --- Postes ------------------------------------------------------------------


def visible_score(j: JobOut) -> float | None:
    return None if isinstance(j.score, Locked) else j.score


def by_relevance(jobs: list[JobOut]) -> list[JobOut]:
    """Offres proposées par pertinence, puis les offres écartées ; à égalité, les plus récentes.
    Tri sur ce que l'utilisateur voit : les offres floutées (sans classement) viennent après, par date."""
    return sorted(jobs, key=lambda j: (j.locked, j.hidden_reason is not None, -(j.match.score if j.match else 0),
                                       -(j.published_on or j.created_at.date()).toordinal(), -j.id))


def list_jobs(
    db: Session,
    user: User,
    *,
    company_id: int | None = None,
    company_name: str | None = None,
    status: ProcessStatus | str | None = None,
    min_score: float | None = None,
    brief: bool = False,
) -> list[JobOut]:
    """Postes avec le statut, la note et le classement DE L'UTILISATEUR, les plus pertinents d'abord.

    status : statut affiché (statut posé par l'utilisateur, ou verdict « nouveau » / « ecartee »).
    brief : sans la description (listes).
    """
    query = select(Job).options(selectinload(Job.company)).order_by(Job.id)
    if company_id is not None:
        query = query.where(Job.company_id == company_id)
    if company_name:
        query = query.join(Company).where(Company.name.ilike(f"%{company_name.strip()}%"))
    apps = user_apps(db, user)
    ctx = assessment_context(db, user)
    out = [job_out(job, apps.get(job.id), ctx, brief) for job in db.scalars(query)]
    if company_id is not None or company_name:
        # Filtre sur l'entreprise : une offre verrouillée n'y figure pas (elle trahirait son entreprise)
        out = [j for j in out if not j.locked]
    if status is not None:
        wanted = status.value if isinstance(status, ProcessStatus) else status
        out = [j for j in out if j.display_status == wanted]
    if min_score is not None:
        out = [j for j in out if (s := visible_score(j)) is not None and s >= min_score]
    return by_relevance(out)


# --- Offres proposées : recherche puis reclassement -------------------------------------------------------
# Comme un RAG : on ne classe pas les milliers d'offres à chaque affichage. Recherche des plus proches du profil
# (similarité des embeddings, déjà calculée pour toutes les offres ouvertes par le Ranker), plus celles que
# Gemini a déjà notées et celles sur lesquelles l'utilisateur a réagi ; puis reclassement de ce seul lot
# (ranking.Ranker.match) et envoi des FEED_SIZE meilleures. Filtres et recherche : en SQL, avant la recherche.

FEED_SIZE = int(os.environ.get("FEED_SIZE", "50"))
FEED_MAX = 500  # « Voir plus » : jusqu'à 500 offres proposées
# Plus proches retenues avant reclassement : de quoi garder FEED_SIZE offres après exclusions et candidatures
FEED_POOL_FACTOR = 2
# Statuts qui sortent une offre de « Pour vous » (elle est dans les candidatures)
PIPELINE = {s for s in ProcessStatus if s not in (ProcessStatus.nouveau, ProcessStatus.pas_interesse)}


@dataclass
class FeedFilters:
    metier: str | None = None
    lieu: str | None = None
    mode: str | None = None
    niveau: str | None = None
    date: int | None = None  # publiées depuis moins de N jours
    salaire: str | None = None  # "affiche" ou minimum en k€
    entreprise: int | None = None
    q: str | None = None

    def conditions(self) -> list:
        out = []
        if self.metier:
            out.append(Job.role_family == self.metier)
        if self.lieu:
            out.append(Job.location.ilike(f"%{self.lieu}%"))
        if self.mode:
            out.append(Job.work_mode == self.mode)
        if self.niveau:
            out.append(Job.seniority_level == self.niveau)
        if self.date:
            since = datetime.now(UTC) - timedelta(days=self.date)
            out.append(or_(Job.published_on >= since.date(),
                           and_(Job.published_on.is_(None), Job.created_at >= since)))
        if self.salaire == "affiche":
            out.append(or_(Job.salary_max_keur.is_not(None), Job.salary_min_keur.is_not(None),
                           and_(Job.salary.is_not(None), Job.salary != "")))
        elif self.salaire and self.salaire.isdigit():
            out.append(func.coalesce(Job.salary_max_keur, Job.salary_min_keur) >= int(self.salaire))
        if self.entreprise:
            out.append(Job.company_id == self.entreprise)
        if q := (self.q or "").strip():
            like = f"%{q}%"
            out.append(or_(*(col.ilike(like) for col in (Job.title, Job.stack, Job.category, Job.location,
                                                          Job.role_type)),
                           Job.company_id.in_(select(Company.id).where(Company.name.ilike(like)))))
        return out


def job_feed(db: Session, user: User, filters: FeedFilters | None = None, sort: str = "match",
             limit: int | None = None) -> tuple[list[JobOut], int]:
    """Offres proposées à l'utilisateur (vues « Pour vous », « J'aime », « Écartées ») et nombre d'offres ouvertes
    qui passent les filtres. « Pour vous » : les `limit` meilleures ; « Écartées » : au plus autant."""
    limit = max(1, min(limit or FEED_SIZE, FEED_MAX))
    conditions = (filters or FeedFilters()).conditions()
    ctx = assessment_context(db, user)
    ranker = ctx.ranker
    apps = user_apps(db, user)

    # 1. Recherche, parmi les offres ouvertes qui passent les filtres
    rows = db.execute(select(Job.id, Job.published_on, Job.created_at, Job.role_family)
                      .where(Job.closed_at.is_(None), *conditions)).all()
    by_date = sorted(rows, key=lambda r: entitlements._ref_date(r[1], r[2]), reverse=True)
    newest = [r[0] for r in by_date]
    pool_size = limit * FEED_POOL_FACTOR
    similarity = ranker.sem_profile if ranker else {}
    if sort == "date":
        pool = newest[:pool_size]
    else:
        # Recherche hybride : les plus proches du profil (embeddings), et les plus proches parmi les offres de ses
        # métiers visés (le critère qui pèse le plus au classement ; une offre bien ciblée mais décrite autrement
        # que le profil serait sinon manquée). Sans embedding : les plus récentes.
        def closest(ids: list[int]) -> list[int]:
            return sorted(ids, key=lambda jid: -similarity.get(jid, -1.0))[:pool_size]

        families = ranker.families if ranker else set()
        pool = closest(newest) + closest([r[0] for r in by_date if r[3] in families])
        # Offres toutes neuves, sans embedding encore : les plus récentes complètent le lot
        pool += [jid for jid in newest if jid not in similarity][:max(5, limit // 5)]
    # Déjà notées par Gemini (retenues : les mieux notées ; écartées : les plus récentes), retours, candidatures
    scored = list(ctx.assessments.values())
    kept = sorted((a for a in scored if a.verdict != "ecartee"),
                  key=lambda a: -float(a.manual_score if a.manual_score is not None else a.score or 0))
    dropped = sorted((a for a in scored if a.verdict == "ecartee"), key=lambda a: a.job_id, reverse=True)
    own = set(ranker.reactions if ranker else ()) | set(apps) | set(ctx.feedback)
    extra = {a.job_id for a in kept[:pool_size]} | {a.job_id for a in dropped[:pool_size]} | own
    if conditions and extra:  # avec des filtres : seulement celles qui y répondent (fermées comprises : J'aime)
        extra = set(db.scalars(select(Job.id).where(Job.id.in_(extra), *conditions)))
    wanted = list(dict.fromkeys([*pool, *sorted(extra)]))

    # 2. Reclassement du seul lot
    jobs = db.scalars(select(Job).where(Job.id.in_(wanted or [-1])).options(selectinload(Job.company))).all()
    out = [job_out(job, apps.get(job.id), ctx, brief=True) for job in jobs]
    if conditions:  # une offre floutée n'apparaît que sans filtre (on ne peut rien filtrer de réel)
        out = [j for j in out if not j.locked]
    if sort == "date":
        out.sort(key=lambda j: (j.published_on or j.created_at.date(), j.id), reverse=True)
    else:
        out = by_relevance(out)

    # 3. Les vues : « Pour vous » limité, « Écartées » limité (les « Pas intéressé » de l'utilisateur d'abord)
    proposed = [j for j in out if j.hidden_reason is None and j.status not in PIPELINE][:limit]
    hidden = [j for j in out if j.hidden_reason is not None and j.closed_at is None]
    hidden = sorted(hidden, key=lambda j: not (j.feedback == "dislike" or j.status == ProcessStatus.pas_interesse))
    keep = {j.id for j in proposed} | {j.id for j in hidden[:limit]} | own
    return [j for j in out if j.id in keep], len(rows)


def get_job(db: Session, user: User, job_id: int) -> JobOut:
    job = db.scalar(select(Job).where(Job.id == job_id).options(selectinload(Job.company)))
    if job is None:
        raise ServiceError(404, "Poste introuvable")
    return job_out(job, user_apps(db, user).get(job_id), assessment_context(db, user))


def find_duplicate(db: Session, company_id: int, title: str, url: str | None,
                   exclude_id: int | None = None) -> Job | None:
    """Offre déjà connue : même URL normalisée, ou même entreprise + même titre normalisé."""
    from .dedup import normalize_url, title_key

    conditions = []
    if (key := normalize_url(url)) is not None:
        conditions.append(Job.url_key == key)
    if (tkey := title_key(title)) is not None:
        conditions.append((Job.company_id == company_id) & (Job.title_key == tkey))
    if not conditions:
        return None
    query = select(Job).where(or_(*conditions))
    if exclude_id is not None:
        query = query.where(Job.id != exclude_id)
    return db.scalars(query.limit(1)).first()


class DuplicateJob(ServiceError):
    def __init__(self, job: Job):
        super().__init__(409, f"Ce poste existe déjà (#{job.id} : {job.title}).")
        self.job = job


def create_job(db: Session, body: JobIn, **extra) -> JobOut:
    get_or_404(db, Company, body.company_id)
    if dup := find_duplicate(db, body.company_id, body.title, body.url):
        raise DuplicateJob(dup)
    job = Job(**body.model_dump(), **extra)
    db.add(job)
    db.commit()
    db.refresh(job, ["company"])
    return job_out(job, None)


def set_job_status(db: Session, user: User, job_id: int, status: ProcessStatus, note: str | None = None) -> JobOut:
    """Change le statut d'un poste pour l'utilisateur (crée le process si besoin)."""
    check_manual_status(status)
    job = get_or_404(db, Job, job_id)
    app = user_apps(db, user).get(job_id)
    # Free : pas de process sur une offre floutée (il la mettrait en clair : voir entitlements.access_for)
    if app is None and entitlements.access_for(db, user).job_is_locked(job):
        raise entitlements.pro_required("Offre réservée à l'offre Pro")
    entitlements.check_process_change(db, user, app.status if app else None, status)
    if app is None:
        app = Application(user_id=user.id, job_id=job_id, status=ProcessStatus.nouveau)
        db.add(app)
    apply_status(app, status, note)
    db.commit()
    db.refresh(job, ["company"])
    return job_out(job, app, assessment_context(db, user))


# --- Process -----------------------------------------------------------------


def list_applications(db: Session, user: User, status: ProcessStatus | None = None) -> list[ApplicationOut]:
    apps = [a for a in user_apps(db, user).values() if a.status != ProcessStatus.nouveau]
    if status is not None:
        apps = [a for a in apps if a.status == status]
    apps.sort(key=lambda a: (a.next_step_date or date.max, -a.updated_at.timestamp()))
    access = entitlements.access_for(db, user)
    return [application_out(a, access) for a in apps]


def update_application(db: Session, user: User, app_id: int, body: ApplicationPatch) -> ApplicationOut:
    app = load_application(db, app_id, user)
    changes = body.model_dump(exclude_unset=True)
    status = changes.pop("status", None)
    if status is not None and status != app.status:
        check_manual_status(status)
        entitlements.check_process_change(db, user, app.status, status)
    for field, value in changes.items():
        setattr(app, field, value)
    if status is not None:
        apply_status(app, status)
    db.commit()
    return application_out(load_application(db, app_id, user), entitlements.access_for(db, user))


# --- Tableau de bord ---------------------------------------------------------


def dashboard(db: Session, user: User) -> DashboardOut:
    jobs = list(db.scalars(select(Job).options(selectinload(Job.company))))
    apps = user_apps(db, user)
    ctx = assessment_context(db, user)
    outs = [job_out(j, apps.get(j.id), ctx) for j in jobs]

    # À traiter : nouveau ou « à regarder », jamais les offres écartées par l'évaluation
    todo_keys = {s.value for s in TODO_STATUSES}
    todo = by_relevance([o for o in outs if o.display_status in todo_keys])
    active = [a for a in apps.values() if a.status in ACTIVE_STATUSES]
    active.sort(key=lambda a: (a.next_step_date or date.max, -a.updated_at.timestamp()))

    access = ctx.access
    counts = jobs_count_by_company(db, access)
    fundings = db.scalars(
        select(Company).order_by(Company.funding_announced_on.desc().nulls_last(), Company.name).limit(3)
    )
    return DashboardOut(
        stats=DashboardStats(
            jobs=len(jobs),
            todo=len(todo),
            active=len(active),
            interviews=sum(1 for a in active if a.status == ProcessStatus.entretien),
            companies=db.scalar(select(func.count(Company.id))) or 0,
        ),
        priority_jobs=todo[:3],
        processes=[application_out(a, access) for a in active[:3]],
        recent_fundings=[company_out(c, counts.get(c.id, 0), access, hide_identity=True) for c in fundings],
    )
