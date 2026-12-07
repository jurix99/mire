"""Entreprises financées qui recrutent, lues sur les job boards des fonds (Getro), sans LLM.

Beaucoup de fonds (General Catalyst, Accel, Insight, Khosla, Thrive…) publient un job board Getro de leur
portefeuille : une page publique par entreprise (`/companies/<slug>`), listée dans `sitemap_companies.xml` et
servie avec ses données (JSON __NEXT_DATA__) : nom, site, stade de levée, type (privée / cotée), offres actives,
lieux, secteurs. Une entreprise de ces boards a levé auprès du fonds et, filtrée ici, recrute : c'est la
découverte « a levé et recrute » faite automatiquement, sans dépendre de la presse ni de l'agent.

Boards lus : les sources « vc_board » actives dont l'URL est un board Getro (les DEFAULT_BOARDS sont ajoutés aux
sources s'ils n'y sont pas ; l'agent et les admins en ajoutent d'autres). Pages publiques seulement, robots.txt
respecté, une page par seconde et par board (Crawl-delay des boards Getro), boards lus en parallèle.

Retenues : entreprise privée, offres actives, stade de levée connu (Seed à Série X ; pas « acquisition »,
« other »…), fondée il y a VC_FOUNDED_YEARS ans au plus (12 par défaut) : un portefeuille contient aussi de vieilles
participations. Une entreprise déjà connue (même nom ou même site) n'est que complétée. Le lien vers son ATS est
lu sur la page d'une de ses offres (champ applicationPath) et sert d'URL carrières : la collecte détecte alors
l'ATS du premier coup.

Passage hebdomadaire (search_runs, kind « vc_boards ») : mis en file par le job quotidien (due). Seules les
entreprises nouvelles dans un sitemap sont lues, sauf une fois par mois (relecture complète).
"""

import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ats
from .dedup import company_name
from .models import Company, SearchRun, Source
from .net import TLS_CONTEXT
from .yc import COUNTRIES, headcount

log = logging.getLogger("mire.vc_boards")

EVERY = timedelta(days=7)
FULL_EVERY = timedelta(days=30)
DELAY_S = 1.0
BUDGET_S = 20 * 60  # par board et par passage (une tâche bloquée plus de 30 min est remise en file)
TIMEOUT = 20
USER_AGENT = "Mozilla/5.0 (compatible; Mire job tracker)"
# Boards Getro vérifiés (sitemap_companies.xml public, robots.txt permissif)
DEFAULT_BOARDS = [
    ("General Catalyst (job board)", "https://jobs.generalcatalyst.com"),
    ("Accel (job board)", "https://jobs.accel.com"),
    ("Insight Partners (job board)", "https://jobs.insightpartners.com"),
    ("Khosla Ventures (job board)", "https://jobs.khoslaventures.com"),
    ("Coatue (job board)", "https://jobs.coatue.com"),
    ("Thrive Capital (job board)", "https://jobs.thrivecap.com"),
    ("Menlo Ventures (job board)", "https://jobs.menlovc.com"),
    ("8VC (job board)", "https://jobs.8vc.com"),
]
REFUSALS_STOP = 5  # refus d'affilée (403, 429) : board arrêté pour ce passage, repris au suivant
# Stades Getro écartés : rachetée, cotée. « other », « series_unknown » ou vide sont gardés (Decagon, Replit,
# Scale AI sont « other » sur leurs boards) : l'ancienneté écarte déjà les vieilles participations.
EXCLUDED_STAGES = {"acquisition", "acquired", "ipo", "public", "exited", "closed", "dead"}
STAGES = {"pre_seed": "Pré-seed", "seed": "Seed", "growth": "Croissance", "late_stage": "Croissance"}
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
COMPANY_PATH = re.compile(r"^/companies/([A-Za-z0-9._-]+)/?$")
JOB_PATH = re.compile(r"^/companies/([A-Za-z0-9._-]+)/jobs/[A-Za-z0-9._-]+$")
JOB_SITEMAP = re.compile(r"/sitemap_jobs\d*\.xml$")
SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
COUNTRIES_EXTRA = {"usa": "US", "u.s.": "US", "uk": "GB"}


@dataclass
class Board:
    name: str  # nom de la source (« Accel (job board) »)
    base: str  # https://jobs.accel.com

    @property
    def fund(self) -> str:
        return re.sub(r"\s*\(job board\)\s*$", "", self.name, flags=re.I)


@dataclass
class BoardResult:
    board: Board
    slugs: list[str] = field(default_factory=list)  # entreprises traitées (lues, ou déjà lues avant)
    remaining: int = 0  # entreprises du sitemap non lues faute de temps (lues au passage suivant)
    companies: list[dict] = field(default_factory=list)  # entreprises lues (données Getro)
    hints: dict[str, str] = field(default_factory=dict)  # slug -> lien de candidature (ATS)
    error: str | None = None


# --- Lecture (réseau, sans base) ---------------------------------------------------------------


def board_base(url: str | None) -> str | None:
    """https://jobs.accel.com/jobs?x -> https://jobs.accel.com (None si ce n'est pas une URL https)."""
    parts = urlsplit((url or "").strip())
    if parts.scheme != "https" or not parts.hostname:
        return None
    return f"https://{parts.hostname}"


def sitemap_urls(xml_text: str) -> list[str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    return [(e.text or "").strip() for e in root.iter(f"{SM}loc") if (e.text or "").strip()]


def next_data(page: str) -> dict:
    m = NEXT_DATA.search(page or "")
    if not m:
        return {}
    try:
        data = json.loads(m[1])
    except ValueError:
        return {}
    return (data.get("props") or {}).get("pageProps") or {}


def application_link(page: str) -> str | None:
    """Page d'une offre Getro -> lien vers l'offre sur l'ATS de l'entreprise, s'il est lisible par Mire.

    Offre récupérée sur la page carrières (source « career_page ») : le lien est dans `url` ;
    `applicationPath` sert aux offres saisies à la main (souvent un e-mail)."""
    job = ((next_data(page).get("initialState") or {}).get("jobs") or {}).get("currentJob") or {}
    for value in (job.get("url"), job.get("applicationPath")):
        link = str(value or "")
        if link.startswith("https://") and ats.ats_links(link):
            return link[:1000]
    return None


class Reader:
    """Lecture polie d'un board : robots.txt, une requête par DELAY_S."""

    def __init__(self, base: str, client: httpx.Client, delay: float = DELAY_S, sleep=time.sleep):
        self.base, self.client, self.delay, self.sleep = base, client, delay, sleep
        self.last = 0.0
        self.refusals = 0  # refus d'affilée
        self.robots = RobotFileParser()
        self.robots.parse(self._text(f"{base}/robots.txt", check=False).splitlines())

    def _text(self, url: str, check: bool = True) -> str:
        if check and not self.robots.can_fetch(USER_AGENT, url):
            return ""
        wait = self.last + self.delay - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self.last = time.monotonic()
        try:
            resp = self.client.get(url)
        except httpx.HTTPError:
            return ""
        self.refusals = self.refusals + 1 if resp.status_code in (403, 429) else 0
        return resp.text if resp.status_code == 200 else ""

    def get(self, path: str) -> str:
        return self._text(self.base + path)


def read_board(board: Board, known: set[str] | None, wanted: Callable[[dict], bool],
               client: httpx.Client | None = None, delay: float = DELAY_S, sleep=time.sleep,
               budget_s: float = BUDGET_S) -> BoardResult:
    """Sitemap des entreprises, page de chaque entreprise hors `known` (slugs déjà lus), puis, pour les retenues,
    une page d'offre (lien vers l'ATS). Au-delà de budget_s, les entreprises restantes attendent le passage suivant."""
    result = BoardResult(board)
    start = time.monotonic()
    deadline, pages_deadline = start + budget_s, start + 0.8 * budget_s  # 20 % gardés pour les offres
    own = client is None
    client = client or httpx.Client(verify=TLS_CONTEXT, timeout=TIMEOUT, follow_redirects=True,
                                    headers={"User-Agent": USER_AGENT})
    try:
        reader = Reader(board.base, client, delay, sleep)
        listed: list[str] = []
        for loc in sitemap_urls(reader.get("/sitemap_companies.xml")):
            if (m := COMPANY_PATH.match(urlsplit(loc).path)) and m[1] not in listed:
                listed.append(m[1])
        if not listed:
            result.error = "aucune entreprise (board Getro illisible ?)"
            return result
        for slug in listed:
            if known is not None and slug in known:
                result.slugs.append(slug)
                continue
            if time.monotonic() >= pages_deadline or reader.refusals >= REFUSALS_STOP:
                result.remaining += 1
                continue
            page = reader.get(f"/companies/{slug}")
            if reader.refusals:  # refusée : pas marquée comme lue, reprise au passage suivant
                result.remaining += 1
                continue
            result.slugs.append(slug)
            company = next_data(page).get("company")
            if isinstance(company, dict) and company.get("name"):
                company["_slug"] = slug
                result.companies.append(company)
        if reader.refusals >= REFUSALS_STOP:
            result.error = "accès refusé par le board (403/429) : lecture reprise au passage suivant"
        need = {c["_slug"] for c in result.companies if wanted(c)}
        jobs: dict[str, str] = {}
        job_maps = [u for u in sitemap_urls(reader.get("/sitemap.xml")) if JOB_SITEMAP.search(u)] if need else []
        for url in job_maps:
            for loc in sitemap_urls(reader.get(urlsplit(url).path)):
                path = urlsplit(loc).path
                if (m := JOB_PATH.match(path)) and m[1] in need:
                    jobs.setdefault(m[1], path)
            if len(jobs) == len(need):
                break
        for slug, path in jobs.items():
            if time.monotonic() >= deadline or reader.refusals >= REFUSALS_STOP:
                break
            if link := application_link(reader.get(path)):
                result.hints[slug] = link
    except Exception as exc:  # noqa: BLE001  (un board en échec n'arrête pas les autres)
        log.warning("Board %s : %s", board.base, exc)
        result.error = type(exc).__name__
    finally:
        if own:
            client.close()
    return result


# --- Filtre et conversion ---------------------------------------------------------------------------


def stage_label(stage: str | None) -> str | None:
    stage = (stage or "").lower()
    if stage in STAGES:
        return STAGES[stage]
    if m := re.fullmatch(r"series_([a-z])", stage):
        return f"Série {m[1].upper()}"
    return None


def wanted(company: dict, today: date | None = None) -> bool:
    """Privée, recrute, ni rachetée ni cotée, fondée récemment (ou date inconnue)."""
    if company.get("orgType") != "private" or not company.get("hasActiveJobs"):
        return False
    if (company.get("stage") or "").lower() in EXCLUDED_STAGES:
        return False
    years = int(os.environ.get("VC_FOUNDED_YEARS", "12"))
    try:
        founded = int(str(company.get("founded") or "")[:4])
    except ValueError:
        return True
    return founded >= (today or date.today()).year - years


def place(locations) -> tuple[str | None, str | None]:
    """Premier lieu Getro (« San Francisco, CA, USA », « Dubai - United Arab Emirates ») -> (ville, pays ISO)."""
    names = [loc.get("name") if isinstance(loc, dict) else loc for loc in locations or []]
    first = next((n for n in names if n), "")
    parts = [p.strip() for p in re.split(r",| - ", first) if p.strip()]
    if not parts:
        return None, None
    key = parts[-1].lower()
    country = COUNTRIES.get(key) or COUNTRIES_EXTRA.get(key)
    return (parts[0][:200] if len(parts) > 1 or country is None else None), country


def fields(company: dict, fund: str, hint: str | None) -> dict:
    website = str(company.get("websiteUrl") or company.get("domain") or "").strip()
    if website and "://" not in website:
        website = f"https://{website}"
    website = website.replace("http://", "https://", 1)
    city, country = place(company.get("locations"))
    tags = [t for t in company.get("industryTags") or [] if t]
    return {
        "name": company_name(str(company["name"]))[:200], "website": website[:1000] or None, "city": city,
        "country": country, "sector": " / ".join(tags[:2])[:200] or None,
        "funding_stage": stage_label(company.get("stage")), "investors": fund[:200],
        "description": (company.get("description") or "")[:500] or None,
        "headcount": headcount(company.get("approxEmployees")), "logo_url": (company.get("logoUrl") or "")[:1000] or None,
        "careers_url": hint,
    }


# --- Passage ---------------------------------------------------------------------------------------


def boards(db: Session) -> list[Board]:
    """Sources vc_board actives avec une URL https (les DEFAULT_BOARDS ajoutés s'ils manquent)."""
    names = set(db.scalars(select(Source.name)))
    for name, url in DEFAULT_BOARDS:
        if name not in names:
            db.add(Source(name=name, kind="vc_board", query=url, added_by="user", auto_readable=True,
                          notes="Board Getro : lu chaque semaine par Mire (vc_boards.py)"))
    db.commit()
    out, seen = [], set()
    for s in db.scalars(select(Source).where(Source.kind == "vc_board", Source.active.is_(True)).order_by(Source.id)):
        if (base := board_base(s.query)) and base not in seen:
            seen.add(base)
            out.append(Board(s.name, base))
    return out


def due(db: Session, now: datetime | None = None) -> bool:
    if os.environ.get("VC_BOARDS_IMPORT", "true").lower() in ("0", "false", "no"):
        return False
    last = db.scalar(select(SearchRun.started_at).where(SearchRun.kind == "vc_boards", SearchRun.status == "termine")
                     .order_by(SearchRun.id.desc()).limit(1))
    if last is None:
        return True
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - last >= EVERY - timedelta(hours=2)


def previous_slugs(db: Session, now: datetime) -> dict[str, set[str]] | None:
    """Slugs déjà lus, par board, depuis la dernière relecture complète (None : relecture complète due)."""
    runs = db.scalars(select(SearchRun).where(SearchRun.kind == "vc_boards", SearchRun.status == "termine")
                      .order_by(SearchRun.id.desc()).limit(10)).all()
    out: dict[str, set[str]] = {}
    for run in runs:
        for base, slugs in ((run.details or {}).get("slugs") or {}).items():
            out.setdefault(base, set()).update(slugs)
        started = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=UTC)
        if (run.details or {}).get("full"):
            return out if now - started < FULL_EVERY else None
    return None


def import_boards(db: Session, read: Callable[..., BoardResult] = read_board, now: datetime | None = None,
                  workers: int = 8, full: bool = False) -> dict:
    """Lit les boards en parallèle (réseau), puis enregistre les entreprises retenues (séquentiel)."""
    from . import services
    from .agent_api import CompanyIndex

    now = now or datetime.now(UTC)
    board_list = boards(db)
    known = None if full else previous_slugs(db, now)
    full = known is None
    run = SearchRun(kind="vc_boards", status="en_cours", details={}, jobs_seen=0, jobs_added=0, jobs_duplicates=0,
                    jobs_closed=0, companies_checked=0, sources_added=0)
    db.add(run)
    db.commit()
    stats = {"boards": len(board_list), "read": 0, "kept": 0, "created": 0, "completed": 0, "remaining": 0}
    errors: list[str] = []
    slugs: dict[str, list[str]] = {}
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(board_list) or 1)),
                                thread_name_prefix="mire-vc") as pool:
            results = list(pool.map(
                lambda b: read(b, None if full else (known or {}).get(b.base, set()), wanted), board_list))
        index = CompanyIndex(db)
        for res in results:
            if res.error:
                errors.append(f"{res.board.fund} : {res.error}")
            slugs[res.board.base] = res.slugs
            stats["read"] += len(res.companies)
            stats["remaining"] += res.remaining
            for item in res.companies:
                if not wanted(item):
                    continue
                stats["kept"] += 1
                data = fields(item, res.board.fund, res.hints.get(item["_slug"]))
                existing = index.find(data["name"], data["website"])
                if existing is None:
                    company = Company(**data, slug=services.slugify(db, data["name"]))
                    db.add(company)
                    db.flush()
                    index.add(company)
                    stats["created"] += 1
                    continue
                changed = [k for k, v in data.items() if v not in (None, "") and getattr(existing, k) in (None, "")]
                for k in changed:
                    setattr(existing, k, data[k])
                if existing.investors and res.board.fund.lower() not in existing.investors.lower():
                    existing.investors = f"{existing.investors}, {res.board.fund}"[:200]
                    changed.append("investors")
                stats["completed"] += bool(changed)
            db.commit()
        run.status = "termine"
    except Exception as exc:
        run.status = "echec"
        errors.append(f"Import interrompu : {type(exc).__name__}")
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        run.companies_checked = stats["created"] + stats["completed"]
        run.details = {**stats, "full": full, "errors": errors, "slugs": slugs}
        run.summary = (f"Boards des fonds : {stats['created']} entreprises ajoutées, {stats['completed']} complétées "
                       f"({stats['kept']} retenues sur {stats['read']} lues, {stats['boards']} boards"
                       + (", relecture complète" if full else "")
                       + (f", {stats['remaining']} à lire au prochain passage" if stats["remaining"] else "") + ")")
        db.commit()
    return stats
