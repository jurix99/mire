"""Levées de fonds lues chaque jour dans la presse spécialisée (flux RSS), extraites par Gemini.

Complète les boards des fonds (vc_boards.py) et l'import YC : une entreprise qui annonce une levée aujourd'hui
(ElevenLabs, Harvey, Etched…) entre dans le référentiel le jour même, quel que soit son fonds.

1. Flux : sources « funding_radar » actives dont l'URL est un flux RSS (DEFAULT_FEEDS ajoutés s'ils manquent :
   TechCrunch Venture, Crunchbase News, Tech.eu, Sifted, SiliconANGLE, Tech Funding News, Maddyness, FrenchWeb).
2. Articles nouveaux seulement (liens déjà vus gardés dans les passages précédents), filtrés par mots-clés
   (raises, funding, Series B, lève, levée…) pour ne pas envoyer toute l'actualité à Gemini.
3. Gemini (modèles les moins chers) extrait, par lots, les levées en capital d'entreprises privées : nom, site
   s'il est cité, tour, montant, investisseurs, lieu. Lancements de fonds, rachats, entrées en bourse, dette et
   subventions sont écartés.
4. Enregistrement : entreprise créée, ou complétée ; sa levée est mise à jour si l'annonce est plus récente que
   celle connue. Mire détecte ensuite son ATS à la collecte, comme pour toute entreprise.

Premier passage : FUNDING_BACKFILL_PAGES pages d'archives par flux (WordPress : `?paged=N`) ; rattrapage à la main
(`python -m app.jobs levees --pages 80`) : archives jusqu'à 24 mois, même après des articles déjà lus.
Passage quotidien (search_runs, kind « levees ») : mis en file par le job quotidien (due).
"""

import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .dedup import company_name
from .llm import LLMError
from .models import Company, SearchRun, Source
from .net import TLS_CONTEXT

log = logging.getLogger("mire.funding_news")

EVERY = timedelta(hours=20)
TIMEOUT = 30
USER_AGENT = "Mozilla/5.0 (compatible; Mire job tracker)"
BATCH = 25  # articles par appel Gemini
SUMMARY_CHARS = 700
SEEN_KEEP = 20_000  # liens d'articles mémorisés
MAX_AGE = timedelta(days=730)  # levées des 24 derniers mois : les archives plus anciennes ne sont pas lues
DEFAULT_FEEDS = [
    ("TechCrunch Venture (RSS)", "https://techcrunch.com/category/venture/feed/"),
    ("Crunchbase News (RSS)", "https://news.crunchbase.com/feed/"),
    ("Tech.eu (RSS)", "https://tech.eu/feed/"),
    ("Sifted (RSS)", "https://sifted.eu/feed"),
    ("SiliconANGLE (RSS)", "https://siliconangle.com/category/news/feed/"),
    ("Tech Funding News (RSS)", "https://techfundingnews.com/feed/"),
    ("Maddyness (RSS)", "https://www.maddyness.com/feed/"),
    ("FrenchWeb (RSS)", "https://www.frenchweb.fr/feed"),
]
FUNDING_WORDS = re.compile(
    r"\b(rais(?:e|es|ed|ing)|funding|fundraise|series [a-k]\b|seed|pre-seed|secures?|lands?|backed|valuation|"
    r"l[èe]ve|l[èe]vent|lev[ée]e|tour de table|financement)\b|[$€£]\s?\d", re.I)
# Conversion approximative en M€ (ordre de grandeur suffisant pour trier et filtrer)
TO_EUR = {"EUR": 1.0, "USD": 0.92, "GBP": 1.17, "CHF": 1.05, "CAD": 0.66, "SEK": 0.087, "NOK": 0.085,
          "DKK": 0.134, "ILS": 0.25, "INR": 0.011, "JPY": 0.0061, "SGD": 0.69, "AUD": 0.6, "PLN": 0.23}
ROUNDS = {"pre-seed": "Pré-seed", "pré-seed": "Pré-seed", "seed": "Seed", "growth": "Croissance",
          "croissance": "Croissance"}
COUNTRY = re.compile(r"^[A-Z]{2}$")
# Sites qui ne sont jamais celui de l'entreprise (médias, réseaux, communiqués)
NOT_COMPANY_SITES = re.compile(
    r"(^|\.)(techcrunch\.com|crunchbase\.com|tech\.eu|sifted\.eu|siliconangle\.com|techfundingnews\.com|"
    r"maddyness\.com|frenchweb\.fr|linkedin\.com|twitter\.com|x\.com|businesswire\.com|prnewswire\.com|"
    r"globenewswire\.com|medium\.com|youtube\.com|bloomberg\.com|reuters\.com)$", re.I)


@dataclass
class Article:
    link: str
    title: str
    published: date | None
    summary: str
    feed: str


# --- Lecture des flux (réseau, sans base) ---------------------------------------------------------


def text_of(value: str | None) -> str:
    value = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return " ".join(value.split())


def parse_feed(xml_text: str, feed: str) -> list[Article]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        title = text_of(item.findtext("title"))
        if not link.startswith(("https://", "http://")) or not title:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "").date()
        except (TypeError, ValueError):
            published = None
        out.append(Article(link[:1000], title[:300], published, text_of(item.findtext("description"))[:SUMMARY_CHARS],
                           feed))
    return out


def fetch_feed(url: str, page: int = 1, client: httpx.Client | None = None) -> str:
    own = client is None
    client = client or httpx.Client(verify=TLS_CONTEXT, timeout=TIMEOUT, follow_redirects=True,
                                    headers={"User-Agent": USER_AGENT})
    try:
        resp = client.get(url, params={"paged": page} if page > 1 else None)
        return resp.text if resp.status_code == 200 else ""
    except httpx.HTTPError:
        return ""
    finally:
        if own:
            client.close()


def is_funding(article: Article) -> bool:
    return bool(FUNDING_WORDS.search(f"{article.title} {article.summary}"))


# --- Extraction (Gemini) -----------------------------------------------------------------------------


class Funding(BaseModel):
    article: int = Field(description="numéro de l'article")
    company: str = Field(description="nom de l'entreprise qui lève")
    website: str | None = Field(default=None, description="site officiel s'il est cité ou certain, sinon null")
    round: str | None = Field(default=None, description="Pre-seed, Seed, Series A… Series J, Growth, ou null")
    amount_millions: float | None = Field(default=None, description="montant en millions, dans la devise d'origine")
    currency: str | None = Field(default=None, description="code ISO : USD, EUR, GBP…")
    investors: str | None = Field(default=None, description="investisseurs principaux, séparés par des virgules")
    city: str | None = None
    country: str | None = Field(default=None, description="pays du siège, code ISO à deux lettres")
    sector: str | None = Field(default=None, description="secteur en 2 à 4 mots")
    description: str | None = Field(default=None, description="ce que fait l'entreprise, une phrase")


class Fundings(BaseModel):
    fundings: list[Funding]


INSTRUCTION = """Tu lis des articles de presse tech (titre et chapeau). Relève UNIQUEMENT les annonces de levée de
fonds en capital (equity) d'une entreprise privée : startup ou scale-up, du pré-seed aux tours de croissance.
Écarte : les fonds d'investissement qui lèvent un fonds, les rachats et fusions, les introductions en bourse et les
entreprises cotées, la dette pure, les subventions, les simples rumeurs, les classements et analyses.
Une entrée par levée annoncée, avec le numéro de l'article. N'invente rien : un champ absent de l'article est null
(le site seulement s'il est cité ou si tu es certain du domaine officiel)."""


# Gemini surchargé ou indisponible un instant (LLMError) : le lot est retenté, après 20 s puis 60 s
RETRY_DELAYS_S = (20, 60)


def extract_batch(llm, batch: list[Article], sleep=time.sleep) -> list[tuple[Article, Funding]]:
    contents = "\n\n".join(f"<article numero=\"{n}\" date=\"{a.published or ''}\">\n{a.title}\n{a.summary}\n</article>"
                           for n, a in enumerate(batch))
    for delay in (*RETRY_DELAYS_S, None):
        try:
            result, _usage = llm.extract_fundings(INSTRUCTION, contents, Fundings)
            break
        except LLMError:
            if delay is None:
                raise
            sleep(delay)
    return [(batch[f.article], f) for f in result.fundings if 0 <= f.article < len(batch) and f.company.strip()]


def extract(llm, articles: list[Article], sleep=time.sleep) -> list[tuple[Article, Funding]]:
    return [pair for i in range(0, len(articles), BATCH) for pair in extract_batch(llm, articles[i:i + BATCH], sleep)]


# --- Enregistrement ----------------------------------------------------------------------------------


def round_label(value: str | None) -> str | None:
    key = (value or "").strip().lower()
    if key in ROUNDS:
        return ROUNDS[key]
    if m := re.fullmatch(r"(?:series|série|serie)\s+([a-k])\+?", key):
        return f"Série {m[1].upper()}"
    return None


def website_of(value: str | None, article_link: str = "") -> str | None:
    """Site de l'entreprise (domaine seul), jamais celui du média qui publie l'article."""
    value = (value or "").strip()
    if not value:
        return None
    host = (urlsplit(value if "://" in value else f"https://{value}").hostname or "").removeprefix("www.")
    media = (urlsplit(article_link).hostname or "").removeprefix("www.")
    if "." not in host or NOT_COMPANY_SITES.search(host) or (media and (host == media or host.endswith("." + media))):
        return None
    return f"https://{host}"[:1000]


def fields(article: Article, f: Funding) -> dict:
    rate = TO_EUR.get((f.currency or "").upper())
    amount = round(f.amount_millions * rate, 1) if f.amount_millions and rate and f.amount_millions < 100_000 else None
    country = (f.country or "").upper()
    return {
        "name": company_name(f.company)[:200], "website": website_of(f.website, article.link), "city": (f.city or "")[:200] or None,
        "country": country if COUNTRY.match(country) else None, "sector": (f.sector or "")[:200] or None,
        "funding_stage": round_label(f.round), "funding_amount_meur": amount,
        "funding_announced_on": article.published, "investors": (f.investors or "")[:200] or None,
        "description": (f.description or "")[:500] or None,
    }


FUNDING_FIELDS = ("funding_stage", "funding_amount_meur", "funding_announced_on", "investors")


def register(db: Session, found: list[tuple[Article, Funding]]) -> dict:
    from . import services
    from .agent_api import CompanyIndex

    stats = {"fundings": len(found), "created": 0, "updated": 0, "skipped": 0}
    index = CompanyIndex(db)
    for article, f in found:
        data = fields(article, f)
        if data["funding_stage"] is None and data["funding_amount_meur"] is None:
            stats["skipped"] += 1  # ni tour ni montant : probablement pas une levée
            continue
        existing = index.find(data["name"], data["website"])
        if existing is None:
            company = Company(**data, slug=services.slugify(db, data["name"]))
            db.add(company)
            db.flush()
            index.add(company)
            stats["created"] += 1
            continue
        changed = False
        for k, v in data.items():
            if v not in (None, "") and getattr(existing, k) in (None, "") and k not in FUNDING_FIELDS:
                setattr(existing, k, v)
                changed = True
        newer = data["funding_announced_on"] and (existing.funding_announced_on is None
                                                  or data["funding_announced_on"] > existing.funding_announced_on)
        if newer:  # levée plus récente que celle connue : elle remplace l'ancienne
            for k in FUNDING_FIELDS:
                if data[k] not in (None, ""):
                    setattr(existing, k, data[k])
            changed = True
        stats["updated"] += changed
    return stats


# --- Passage -----------------------------------------------------------------------------------------


def feeds(db: Session) -> list[tuple[str, str]]:
    names = set(db.scalars(select(Source.name)))
    for name, url in DEFAULT_FEEDS:
        if name not in names:
            db.add(Source(name=name, kind="funding_radar", query=url, added_by="user", auto_readable=True,
                          notes="Flux RSS : levées extraites chaque jour par Mire (funding_news.py)"))
    db.commit()
    rows = db.scalars(select(Source).where(Source.kind == "funding_radar", Source.active.is_(True),
                                           Source.query.like("https://%")).order_by(Source.id))
    return [(s.name, s.query) for s in rows if re.search(r"feed|rss", s.query, re.I)]


def due(db: Session, now: datetime | None = None) -> bool:
    if os.environ.get("FUNDING_NEWS", "true").lower() in ("0", "false", "no"):
        return False
    last = db.scalar(select(SearchRun.started_at).where(SearchRun.kind == "levees", SearchRun.status == "termine")
                     .order_by(SearchRun.id.desc()).limit(1))
    if last is None:
        return True
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - last >= EVERY


def seen_links(db: Session) -> list[str] | None:
    """Liens déjà traités (None : aucun passage réussi, premier passage avec archives)."""
    details = db.scalar(select(SearchRun.details).where(SearchRun.kind == "levees", SearchRun.status == "termine")
                        .order_by(SearchRun.id.desc()).limit(1))
    return None if details is None else list((details or {}).get("links") or [])


def import_news(db: Session, llm, fetch=fetch_feed, pages: int | None = None, sleep=time.sleep) -> dict:
    seen = seen_links(db)
    oldest = date.today() - MAX_AGE
    backfill = pages is not None  # rattrapage demandé : on continue après les articles déjà lus
    pages = pages or (int(os.environ.get("FUNDING_BACKFILL_PAGES", "5")) if seen is None else 1)
    known = set(seen or [])
    run = SearchRun(kind="levees", status="en_cours", details={}, jobs_seen=0, jobs_added=0, jobs_duplicates=0,
                    jobs_closed=0, companies_checked=0, sources_added=0)
    db.add(run)
    db.commit()
    stats = {"feeds": 0, "articles": 0, "candidates": 0, "fundings": 0, "created": 0, "updated": 0, "skipped": 0}
    errors: list[str] = []
    fresh: list[Article] = []
    failed: set[str] = set()  # articles que Gemini n'a pas pu lire : non marqués comme lus (repris plus tard)
    try:
        for name, url in feeds(db):
            stats["feeds"] += 1
            for page in range(1, pages + 1):
                items = parse_feed(fetch(url, page), name)
                if not items:
                    if page == 1:
                        errors.append(f"{name} : flux illisible")
                    break
                recent = [a for a in items if a.published is None or a.published >= oldest]
                new = [a for a in recent if a.link not in known]
                for a in new:
                    known.add(a.link)
                fresh += new
                if len(recent) < len(items) or (len(new) < len(items) and not backfill):
                    break  # articles de plus de 24 mois, ou (passage quotidien) on rejoint ce qui a déjà été lu
        stats["articles"] = len(fresh)
        candidates = [a for a in fresh if is_funding(a)]
        stats["candidates"] = len(candidates)
        if candidates:
            if llm is None:
                raise RuntimeError("Gemini non configuré (GEMINI_API_KEY)")
            # Lot par lot, enregistré au fur et à mesure : un lot que Gemini ne lit pas (indisponible malgré les
            # nouvelles tentatives) n'arrête pas le rattrapage, ses articles seront repris au passage suivant
            for i in range(0, len(candidates), BATCH):
                batch = candidates[i:i + BATCH]
                try:
                    found = extract_batch(llm, batch, sleep)
                except LLMError:
                    failed |= {a.link for a in batch}
                    continue
                for key, value in register(db, found).items():
                    stats[key] += value
                db.commit()
            if failed:
                errors.append(f"{len(failed)} articles non analysés (Gemini indisponible) : repris au prochain passage")
                if len(failed) == len(candidates):
                    raise LLMError("Gemini indisponible : aucun article analysé")
        run.status = "termine"
    except Exception as exc:
        run.status = "echec"
        errors.append(f"Import interrompu : {type(exc).__name__}")
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        run.companies_checked = stats["created"] + stats["updated"]
        links = [a.link for a in fresh if a.link not in failed] + list(seen or [])
        # Échec : les articles lus ne sont pas marqués comme traités (repris au passage suivant)
        run.details = {**stats, "errors": errors, "links": links[:SEEN_KEEP] if run.status == "termine" else []}
        run.summary = (f"Levées dans la presse : {stats['created']} entreprises ajoutées, {stats['updated']} mises à "
                       f"jour ({stats['fundings']} levées dans {stats['candidates']} articles retenus sur "
                       f"{stats['articles']} nouveaux, {stats['feeds']} flux)")
        db.commit()
    return stats
