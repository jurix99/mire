"""Offres Free / Pro : le SEUL endroit qui décide du plan d'un utilisateur, de ses limites et de ce qu'il voit.

- plan_of(db, user) : « free » ou « pro », calculé à partir de la table subscriptions (écrite par le webhook
  Stripe, voir billing.py), ou de l'ESSAI Pro : TRIAL_DAYS jours après la création du compte (défaut 0 = pas
  d'essai), sans carte bancaire ; ensuite, retour au Free sans rien perdre (seuls les nouveaux usages au-delà des
  limites Free sont bloqués).
- PLAN_LIMITS : toutes les limites, à ajuster ici sans toucher au reste.
- usage / check_quota : quotas calculés sur les tables existantes (pas de table de compteurs).
- access_for : contexte de lecture (offres en clair, entreprises floutées) utilisé par services.job_out et
  services.company_out pour MASQUER côté serveur. Une donnée réservée au Pro n'est jamais envoyée à un
  utilisateur Free : elle est remplacée par un objet Locked dont le texte est factice (lock()).

BILLING_ENABLED=false (défaut) : tout le monde est Pro (dev local, tests existants).
PRO_USER_EMAILS : comptes toujours Pro (séparés par des virgules).
"""

import os
import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from .db import get_db
from .models import (
    ACTIVE_STATUSES,
    Application,
    ApplicationGeneration,
    ChatConversation,
    ChatMessage,
    Company,
    Job,
    JobAssessment,
    ProcessStatus,
    ProfileImport,
    Subscription,
    User,
)
from .schemas import Locked
from .users import current_user

# None = illimité. Booléens = fonction ouverte ou non.
PLAN_LIMITS: dict[str, dict[str, Any]] = {
    "free": {
        # Offres en clair : parmi les offres ouvertes classées par pertinence pour l'utilisateur, les
        # « teaser_jobs » premières restent floutées (aperçu du Pro), les « visible_jobs » suivantes sont en
        # clair, toutes les autres floutées. Les offres où l'utilisateur a un process restent en clair.
        "visible_jobs": 2,
        "teaser_jobs": 1,
        "assessments_per_week": 20,  # évaluations Gemini en tâche de fond (7 jours glissants)
        "assessment_priority": 1,  # ordre de passage dans la tâche de fond (0 = en premier)
        "active_processes": 10,  # process « À regarder » + en cours
        "imports_total": 1,  # imports de profil (LinkedIn, PDF ou texte), au total
        "profile_analysis": False,  # /api/profile/analyze
        "rules_synthesis": False,  # /api/profile/rules/synthesize
        "chat_per_month": 10,  # messages à l'assistant par mois civil
        # Récapitulatif des nouvelles offres par e-mail (digest.py) : ouvert au Free, avec le même masquage que
        # l'app (offres floutées seulement comptées) ; c'est ce qui fait revenir, et un argument pour passer Pro
        "digest_email": True,
        # Analytics « Marché » : période, taille des listes, indicateurs en clair ; le reste est flouté
        # (nombre d'éléments cachés seulement) ; « Toi face au marché » réservé au Pro
        "market_periods": ["90j"],  # listes (pas de tuples) : identiques une fois passées en JSON (/api/me)
        "market_top": 5,
        "market_open_indicators": ["skills", "roles", "timeline"],  # courbes : vitrine, ouvertes en Free
        "market_me": False,
        # Candidatures préparées (page Candidature) : réservées au Pro (0 = fenêtre Pro)
        "prepare_application_per_day": 0,
        "regenerate_field_per_day": 0,
    },
    "pro": {
        "visible_jobs": None,
        "teaser_jobs": 0,
        "assessments_per_week": None,
        "assessment_priority": 0,
        "active_processes": None,
        "imports_total": None,
        "profile_analysis": True,
        "rules_synthesis": True,
        "chat_per_month": 300,  # garde-fou contre les abus
        "digest_email": True,
        "market_periods": None,  # toutes
        "market_top": 10,
        "market_open_indicators": None,  # tous
        "market_me": True,
        "prepare_application_per_day": 5,  # préparations (CV adapté, lettre, réponses) par jour, heure de Paris
        "regenerate_field_per_day": 30,  # régénérations d'un champ par jour
        # Prix affichés, en euros TTC (libellés : price_labels). Les montants facturés sont ceux des prix Stripe
        # (STRIPE_PRICE_MONTHLY / _PASS_3M) : les garder égaux, et les CGV (art. 3) à jour.
        "price_monthly_ttc": 10,
        "price_pass_3m_ttc": 25,
        "pass_days": 90,  # durée d'un Pass (prolongée si un Pass est racheté avant la fin)
    },
}

PARIS = ZoneInfo("Europe/Paris")
PAST_DUE_GRACE = timedelta(days=3)  # abonnement impayé : encore Pro pendant ce délai (mise à jour de la carte)
PASS_DURATION = timedelta(days=PLAN_LIMITS["pro"]["pass_days"])
RECENT_FUNDING_DAYS = 183  # « levées récentes » du bandeau Entreprises
PUBLIC_DELAY_DAYS = 7  # landing (visiteur non connecté) : entreprises ayant une offre de plus de N jours

# Statuts qui comptent dans le quota de process (les statuts terminaux restent toujours possibles)
PROCESS_QUOTA_STATUSES = ACTIVE_STATUSES | {ProcessStatus.a_postuler, ProcessStatus.prete}

# Quota -> clé de PLAN_LIMITS
QUOTAS = {
    "chat": "chat_per_month",
    "imports": "imports_total",
    "processes": "active_processes",
    "assessments": "assessments_per_week",
    "prepare": "prepare_application_per_day",
    "regenerate": "regenerate_field_per_day",
}
QUOTA_MESSAGES = {
    "chat": "messages à l'assistant ce mois-ci",
    "imports": "import de profil",
    "processes": "process actifs",
    "assessments": "évaluations cette semaine",
    "prepare": "candidatures préparées aujourd'hui",
    "regenerate": "réponses régénérées aujourd'hui",
}


def _env_bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def billing_enabled() -> bool:
    """Lu à chaque appel : les tests changent la variable avec monkeypatch."""
    return _env_bool("BILLING_ENABLED")


def pro_emails() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("PRO_USER_EMAILS", "").split(",") if e.strip()}


def admin_emails() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}


def is_admin(user: User) -> bool:
    """Seuls les admins modifient le radar partagé (entreprises, postes, logos, sources, vérifications ATS).

    BILLING_ENABLED=false (usage personnel, dev, tests existants) : tout le monde est admin.
    Sinon : les e-mails de ADMIN_EMAILS. L'agent (jeton) et la collecte alimentent le radar sans passer par ici.
    """
    return not billing_enabled() or bool(user.email and user.email.strip().lower() in admin_emails())


def now() -> datetime:
    return datetime.now(UTC)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite renvoie des dates naïves (UTC) : on les rend comparables."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# --- Plan ---------------------------------------------------------------------------------------


def _subscriptions(db: Session, user: User) -> list[Subscription]:
    return list(db.scalars(select(Subscription).where(Subscription.user_id == user.id)))


def grants_pro(s: Subscription, at: datetime) -> bool:
    end = aware(s.current_period_end)
    if s.kind == "pass":
        return s.status == "paid" and end is not None and end > at
    if s.status == "active":
        return True
    if s.status == "past_due" and s.past_due_since and aware(s.past_due_since) > at - PAST_DUE_GRACE:
        return True
    # Résilié à la fin de la période : Pro jusqu'à cette date
    return bool(s.cancel_at_period_end and end and end > at
                and s.status not in ("canceled", "incomplete", "incomplete_expired", "unpaid"))


def _forced_pro(user: User) -> bool:
    return not billing_enabled() or bool(user.email and user.email.strip().lower() in pro_emails())


def trial_days() -> int:
    """Durée de l'essai Pro offert à la création du compte (TRIAL_DAYS, 0 = aucun essai)."""
    try:
        return max(0, int(os.environ.get("TRIAL_DAYS", "0") or 0))
    except ValueError:
        return 0


def trial_until(user: User) -> datetime | None:
    """Fin de l'essai Pro de l'utilisateur, s'il est EN COURS (None sinon)."""
    days = trial_days()
    created = aware(user.created_at)
    if not days or created is None:
        return None
    end = created + timedelta(days=days)
    return end if end > now() else None


def plan_of(db: Session, user: User) -> str:
    if _forced_pro(user):
        return "pro"
    at = now()
    if any(grants_pro(s, at) for s in _subscriptions(db, user)):
        return "pro"
    return "pro" if trial_until(user) else "free"


def pro_until(db: Session, user: User) -> datetime | None:
    """Date de fin la plus lointaine parmi les droits en cours, essai compris (None si aucun, ou Pro « forcé »)."""
    at = now()
    ends = [aware(s.current_period_end) for s in _subscriptions(db, user)
            if grants_pro(s, at) and s.current_period_end is not None]
    if trial := trial_until(user):
        ends.append(trial)
    return max(ends) if ends else None


def limits(plan: str) -> dict[str, Any]:
    return PLAN_LIMITS[plan]


# --- Usage et quotas -------------------------------------------------------------------------------


def _month_start(at: datetime) -> datetime:
    return at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def day_start(at: datetime | None = None) -> datetime:
    """Début du jour civil en cours, heure de Paris (quotas « par jour »)."""
    local = (at or now()).astimezone(PARIS)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def week_start(at: datetime | None = None) -> datetime:
    return (at or now()) - timedelta(days=7)


def usage_of(db: Session, user: User, kind: str) -> int:
    at = now()
    match kind:
        case "chat":
            return db.scalar(
                select(func.count(ChatMessage.id)).join(ChatConversation)
                .where(ChatConversation.user_id == user.id, ChatMessage.role == "user",
                       ChatMessage.created_at >= _month_start(at))
            ) or 0
        case "imports":
            return db.scalar(select(func.count(ProfileImport.id)).where(
                ProfileImport.user_id == user.id, ProfileImport.kind == "import")) or 0
        case "processes":
            return db.scalar(select(func.count(Application.id)).where(
                Application.user_id == user.id, Application.status.in_(PROCESS_QUOTA_STATUSES))) or 0
        case "assessments":
            # Évaluations par Gemini seulement (les exclusions par règles et les notes manuelles sont gratuites)
            return db.scalar(select(func.count(JobAssessment.id)).where(
                JobAssessment.user_id == user.id, JobAssessment.assessed_at >= week_start(at),
                JobAssessment.model.not_in(("regles", "manuel")))) or 0
        case "prepare" | "regenerate":
            # Journal des générations : une ligne par préparation mise en file / régénération réussie
            return db.scalar(select(func.count(ApplicationGeneration.id)).where(
                ApplicationGeneration.user_id == user.id, ApplicationGeneration.kind == kind,
                ApplicationGeneration.created_at >= day_start(at))) or 0
    raise ValueError(kind)


def usage(db: Session, user: User) -> dict[str, int]:
    return {kind: usage_of(db, user, kind) for kind in QUOTAS}


class PlanError(HTTPException):
    """402 : fonction réservée au Pro, ou quota du plan Free atteint. detail = {code, message, …}."""

    def __init__(self, detail: dict):
        super().__init__(402, detail)
        self.message = detail.get("message", "Réservé à l'offre Pro")


def pro_required(message: str = "Réservé à l'offre Pro") -> PlanError:
    return PlanError({"code": "pro_required", "message": message})


def remaining(db: Session, user: User, kind: str, plan: str | None = None) -> int | None:
    """Unités restantes pour ce quota (None = illimité)."""
    limit = limits(plan or plan_of(db, user))[QUOTAS[kind]]
    return None if limit is None else max(0, limit - usage_of(db, user, kind))


def check_quota(db: Session, user: User, kind: str) -> None:
    plan = plan_of(db, user)
    limit = limits(plan)[QUOTAS[kind]]
    if limit is None:
        return
    used = usage_of(db, user, kind)
    if used >= limit:
        what = QUOTA_MESSAGES[kind]
        prefix = "Limite Free atteinte" if plan == "free" else "Limite atteinte"
        raise PlanError({"code": "quota", "kind": kind, "limit": limit, "used": used, "plan": plan,
                         "message": f"{prefix} ({used}/{limit} {what})"})


def check_generation(db: Session, user: User, kind: str) -> None:
    """Préparation / régénération d'une candidature : 402 pro_required si le plan n'y a pas accès (limite 0),
    402 quota si la limite du jour est atteinte."""
    if limits(plan_of(db, user))[QUOTAS[kind]] == 0:
        raise pro_required("La préparation des candidatures est réservée à l'offre Pro")
    check_quota(db, user, kind)


def check_process_change(db: Session, user: User, before: ProcessStatus | None, after: ProcessStatus) -> None:
    """Quota des process actifs : seulement quand un process ENTRE dans les statuts comptés
    (un passage à un statut terminal, ou d'un statut actif à un autre, reste toujours possible)."""
    if after in PROCESS_QUOTA_STATUSES and before not in PROCESS_QUOTA_STATUSES:
        check_quota(db, user, "processes")


def RequirePro(feature: str | None = None):  # noqa: N802 (dépendance FastAPI, nommée comme un type)
    """Dépendance FastAPI : 402 {code: pro_required} si le plan n'a pas accès.

    RequirePro() : plan Pro exigé ; RequirePro("profile_analysis") : selon le drapeau de PLAN_LIMITS.
    """

    def dependency(db: Annotated[Session, Depends(get_db)], user: Annotated[User, Depends(current_user)]) -> None:
        plan = plan_of(db, user)
        allowed = plan == "pro" if feature is None else bool(limits(plan)[feature])
        if not allowed:
            raise pro_required()

    return Depends(dependency)


ADMIN_MESSAGE = "Modification du radar réservée aux administrateurs"


def require_admin(user: Annotated[User, Depends(current_user)]) -> None:
    if not is_admin(user):
        raise HTTPException(403, {"code": "admin_required", "message": ADMIN_MESSAGE})


# Dépendance FastAPI des routes d'écriture sur les données partagées : 403 {code: admin_required}
RequireAdmin = Depends(require_admin)


# --- Contexte de lecture (masquage) -----------------------------------------------------------------


def _ref_date(published_on: date | None, created_at: datetime | None) -> datetime:
    if published_on is not None:
        return datetime(published_on.year, published_on.month, published_on.day, tzinfo=UTC)
    return aware(created_at) or now()


def job_date(job: Job) -> datetime:
    """Date de référence d'une offre : publication, sinon ajout dans Mire."""
    return _ref_date(job.published_on, job.created_at)


@dataclass
class Access:
    """Ce que l'utilisateur courant peut voir. full = Pro (rien n'est masqué)."""

    plan: str = "pro"
    visible_job_ids: set[int] = field(default_factory=set)  # Free : offres en clair (le reste est flouté)
    locked_company_ids: set[int] = field(default_factory=set)  # entreprises entièrement floutées (Free)

    @property
    def full(self) -> bool:
        return self.plan == "pro"

    @property
    def top_ids(self) -> set[int]:
        """Offres dont la note est visible (Free : les offres en clair)."""
        return self.visible_job_ids

    def job_is_locked(self, job: Job) -> bool:
        return not self.full and job.id not in self.visible_job_ids

    def company_is_locked(self, company_id: int) -> bool:
        return company_id in self.locked_company_ids


FULL_ACCESS = Access()


def rank_jobs(db: Session, user: User, job_ids: list[int]) -> list[int]:
    """Offres classées par pertinence pour l'utilisateur : retenues avant écartées, puis note (corrigée, sinon
    calculée), similarité de la présélection, et enfin les plus récentes. Sans évaluation : après les notées."""
    wanted = set(job_ids)
    # Colonnes seulement, et sans « IN (18 000 ids) » : filtré ici (appelé avec toutes les offres ouvertes)
    assessed = {jid: row for jid, *row in db.execute(select(
        JobAssessment.job_id, JobAssessment.manual_score, JobAssessment.score, JobAssessment.similarity,
        JobAssessment.verdict).where(JobAssessment.user_id == user.id)) if jid in wanted}
    dates = {jid: _ref_date(p, c) for jid, p, c in db.execute(select(Job.id, Job.published_on, Job.created_at))
             if jid in wanted}

    def key(job_id: int):
        manual, auto, similarity, verdict = assessed.get(job_id, (None, None, None, None))
        score = manual if manual is not None else auto
        return (verdict == "ecartee", score is None, -float(score or 0),
                -float(similarity or 0), -dates[job_id].timestamp(), job_id)

    return sorted(job_ids, key=key)


ACCESS_CACHE = "mire_access"


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _forget_access(session: Session) -> None:
    """Droits calculés pour la requête : oubliés dès qu'une écriture est validée ou annulée."""
    session.info.pop(ACCESS_CACHE, None)


def access_for(db: Session, user: User) -> Access:
    """Droits de l'utilisateur, calculés UNE fois par requête (session) : le classement de toutes les offres
    ouvertes qu'il demande est coûteux, et /api/me, /api/jobs, /api/companies en ont besoin plusieurs fois."""
    cache = db.info.setdefault(ACCESS_CACHE, {})
    if user.id not in cache:
        cache[user.id] = _access_for(db, user)
    return cache[user.id]


def _access_for(db: Session, user: User) -> Access:
    plan = plan_of(db, user)
    if plan == "pro":
        return FULL_ACCESS
    lim = limits(plan)
    own = set(db.scalars(select(Application.job_id).where(Application.user_id == user.id)))
    # Les offres suivies restent dans le classement : en suivre une (ou la marquer « pas intéressé ») ne libère
    # pas sa place, sinon on dévoilerait toutes les offres une à une
    ranked = rank_jobs(db, user, list(db.scalars(select(Job.id).where(Job.closed_at.is_(None)))))
    teaser, n = lim["teaser_jobs"], lim["visible_jobs"]
    visible = set(ranked[teaser:teaser + n]) | own
    # Entreprises : en clair seulement si au moins une de leurs offres l'est
    visible_companies = set(db.scalars(select(Job.company_id).where(Job.id.in_(visible or {-1}))))
    locked = set(db.scalars(select(Company.id))) - visible_companies
    return Access(plan=plan, visible_job_ids=visible, locked_company_ids=locked)


def public_company_ids(db: Session) -> set[int]:
    """Entreprises qu'un visiteur non connecté peut voir (landing) : celles qui ont au moins une offre publiée
    il y a plus de PUBLIC_DELAY_DAYS jours."""
    cutoff = now() - timedelta(days=PUBLIC_DELAY_DAYS)
    return {cid for cid, p, c in db.execute(select(Job.company_id, Job.published_on, Job.created_at)).all()
            if _ref_date(p, c) <= cutoff}


# --- Texte factice ----------------------------------------------------------------------------------

_rng = random.Random()  # jamais initialisé avec la vraie valeur
_LOREM = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore "
          "et dolore magna aliqua enim ad minim veniam quis nostrud exercitation ullamco laboris nisi aliquip "
          "ex ea commodo consequat duis aute irure in reprehenderit voluptate velit esse cillum fugiat nulla "
          "pariatur excepteur sint occaecat cupidatat non proident sunt culpa qui officia deserunt mollit anim "
          "id est laborum").split()


PLACEHOLDER_MAX = 1500
# Texte factice mélangé une fois, dans lequel chaque valeur floutée prend un extrait au hasard : un seul tirage
# par valeur (au lieu d'un par mot : 4 millions de tirages pour une liste de 18 000 offres floutées)
_LOREM_TEXT = " ".join(_rng.choice(_LOREM) for _ in range(PLACEHOLDER_MAX // 2))


def placeholder(length: int) -> str:
    """Texte factice de longueur voisine (arrondie) : seule la longueur de la vraie valeur est utilisée."""
    step = 10 if length < 200 else 100
    target = max(6, min(PLACEHOLDER_MAX, round(length / step) * step))
    start = _LOREM_TEXT.find(" ", _rng.randrange(len(_LOREM_TEXT) - target - 20)) + 1
    return _LOREM_TEXT[start:start + target].strip().capitalize()


def lock(value: Any) -> Locked | None:
    """Valeur réservée au Pro -> Locked (None reste None : rien à flouter)."""
    if value is None or value == "" or value == []:
        return None if value is None else value
    if isinstance(value, bool):
        return Locked(placeholder="Oui")
    if isinstance(value, int | float | Decimal):
        return Locked(placeholder=f"{_rng.randint(1, 99)},{_rng.randint(0, 9)}")
    if isinstance(value, datetime | date):
        return Locked(placeholder=f"{_rng.randint(1, 28):02d}/{_rng.randint(1, 12):02d}/20{_rng.randint(20, 29)}")
    if isinstance(value, list):
        return Locked(placeholder=placeholder(sum(len(str(v)) + 2 for v in value)))
    return Locked(placeholder=placeholder(len(str(value))))


# --- Résumé pour /api/me --------------------------------------------------------------------------------


def locked_counts(db: Session, user: User, plan: str) -> tuple[int, int]:
    """Bandeaux du plan Free : (offres ouvertes floutées, levées récentes floutées)."""
    if plan == "pro":
        return 0, 0
    at = now()
    open_ids = set(db.scalars(select(Job.id).where(Job.closed_at.is_(None))))
    jobs = len(open_ids - access_for(db, user).visible_job_ids)
    fundings = db.scalar(select(func.count(Company.id)).where(
        Company.funding_announced_on >= (at - timedelta(days=RECENT_FUNDING_DAYS)).date())) or 0
    return jobs, fundings


def billing_summary(db: Session, user: User) -> dict:
    plan = plan_of(db, user)
    at = now()
    granting = [s for s in _subscriptions(db, user) if grants_pro(s, at)]
    current = max(granting, key=lambda s: aware(s.current_period_end) or at, default=None)
    locked_jobs, locked_fundings = locked_counts(db, user, plan)
    pro = PLAN_LIMITS["pro"]
    # Essai : Pro seulement grâce à l'essai (aucun abonnement ni Pass en cours, Pro non « forcé »)
    trial = trial_until(user) if plan == "pro" and not granting and not _forced_pro(user) else None
    return {
        "enabled": billing_enabled(),
        "plan": plan,
        "trial": trial is not None,
        "trial_until": trial,
        "trial_days": trial_days(),
        "pro_until": pro_until(db, user),
        "cancel_at_period_end": bool(current and current.kind == "subscription" and current.cancel_at_period_end),
        "kind": current.kind if current else None,
        "past_due": any(s.status == "past_due" for s in granting),
        "limits": limits(plan),
        "pro_limits": pro,
        "usage": usage(db, user),
        "locked_jobs": locked_jobs,
        "locked_fundings": locked_fundings,
        "prices": price_labels(),
    }


def _eur(value: float) -> str:
    """10 -> « 10 € », 8.333 -> « 8,33 € »."""
    text = f"{value:.2f}".replace(".", ",").removesuffix(",00")
    return f"{text} €"


def price_labels() -> dict[str, str]:
    """Libellés des prix (app et landing). Le Pass 3 mois est l'offre mise en avant : son prix par mois et ce qu'il
    fait économiser sur trois mois d'abonnement (absent s'il n'en fait pas économiser)."""
    pro = PLAN_LIMITS["pro"]
    monthly, pass_3m = pro["price_monthly_ttc"], pro["price_pass_3m_ttc"]
    labels = {
        "monthly": f"{_eur(monthly)} TTC / mois",
        "pass_3m": f"{_eur(pass_3m)} TTC pour 3 mois",
        "pass_per_month": f"{_eur(pass_3m / 3)} par mois",
        "pass_days": str(pro["pass_days"]),
    }
    if (saving := 3 * monthly - pass_3m) > 0:
        labels["pass_saving"] = f"{_eur(saving)} de moins que trois mois d'abonnement"
    return labels
