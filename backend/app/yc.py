"""Import des entreprises Y Combinator récentes qui recrutent, dans le monde entier, sans LLM.

Source : l'annuaire public de YC republié en JSON par le projet yc-oss (https://yc-oss.github.io/api/), un
fichier par promotion (`batches/winter-2025.json`). Une entreprise YC a levé des fonds (seed YC au moins) :
c'est un complément gratuit à la découverte par l'agent (levées annoncées dans la presse).

Retenues : promotions des YC_MONTHS derniers mois (24 par défaut : « a levé il y a 2 ans au plus »), statut
« Active », « isHiring ». YC_REGIONS (ex. « Europe,Remote ») restreint aux régions listées ; vide = monde entier.
Une entreprise déjà connue (même nom ou même site) n'est que complétée (champs vides) ; Mire détecte ensuite son
ATS à la collecte, comme pour toute entreprise.

Passage hebdomadaire (search_runs, kind « yc ») : mis en file par le job quotidien (due).
"""

import logging
import os
from datetime import UTC, date, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Company, SearchRun
from .net import TLS_CONTEXT

log = logging.getLogger("mire.yc")

BATCH_URL = "https://yc-oss.github.io/api/batches/{slug}.json"
EVERY = timedelta(days=7)
# Mois approximatif du Demo Day de chaque saison : sert de date de levée
SEASONS = {"winter": 3, "spring": 6, "summer": 9, "fall": 12}

COUNTRIES = {
    "united states": "US", "usa": "US", "us": "US", "united states of america": "US", "united kingdom": "GB",
    "uk": "GB", "england": "GB", "scotland": "GB", "france": "FR", "germany": "DE", "canada": "CA", "india": "IN",
    "spain": "ES", "netherlands": "NL", "the netherlands": "NL", "sweden": "SE", "switzerland": "CH",
    "israel": "IL", "singapore": "SG", "brazil": "BR", "mexico": "MX", "nigeria": "NG", "kenya": "KE",
    "australia": "AU", "ireland": "IE", "italy": "IT", "portugal": "PT", "poland": "PL", "denmark": "DK",
    "norway": "NO", "finland": "FI", "belgium": "BE", "austria": "AT", "estonia": "EE", "japan": "JP",
    "south korea": "KR", "korea": "KR", "china": "CN", "indonesia": "ID", "colombia": "CO", "argentina": "AR",
    "chile": "CL", "peru": "PE", "egypt": "EG", "united arab emirates": "AE", "uae": "AE", "pakistan": "PK",
    "turkey": "TR", "turkiye": "TR", "greece": "GR", "czech republic": "CZ", "czechia": "CZ", "romania": "RO",
    "ukraine": "UA", "lithuania": "LT", "latvia": "LV", "hong kong": "HK", "taiwan": "TW", "philippines": "PH",
    "vietnam": "VN", "thailand": "TH", "malaysia": "MY", "new zealand": "NZ", "south africa": "ZA",
    "luxembourg": "LU", "hungary": "HU", "bulgaria": "BG", "croatia": "HR", "serbia": "RS", "slovenia": "SI",
    "iceland": "IS", "saudi arabia": "SA", "ghana": "GH", "rwanda": "RW", "uruguay": "UY",
}


def batches(today: date, months: int) -> list[tuple[str, str, date]]:
    """[(slug, libellé, date approximative)] des promotions des `months` derniers mois, la plus récente d'abord
    (la promotion en cours comprise : ses entreprises viennent de lever)."""
    oldest = today - timedelta(days=round(months * 30.44))
    out = []
    for year in range(today.year + 1, oldest.year - 1, -1):
        for season, month in sorted(SEASONS.items(), key=lambda s: -s[1]):
            when = date(year, month, 15)
            if oldest <= when <= today + timedelta(days=120):
                out.append((f"{season}-{year}", f"{season.capitalize()} {year}", when))
    return out


def fetch_batch(slug: str) -> list[dict]:
    """Entreprises d'une promotion ; [] si la promotion n'est pas (encore) publiée."""
    with httpx.Client(verify=TLS_CONTEXT, timeout=30, headers={"User-Agent": "Mire job tracker"}) as client:
        resp = client.get(BATCH_URL.format(slug=slug))
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
    return data if isinstance(data, list) else []


def place(all_locations: str | None) -> tuple[str | None, str | None]:
    """(ville, pays ISO) du premier lieu : « London, England, United Kingdom » -> (« London », « GB »)."""
    first = (all_locations or "").split(";")[0].strip()
    if not first:
        return None, None
    parts = [p.strip() for p in first.split(",") if p.strip()]
    country = COUNTRIES.get(parts[-1].lower()) if parts else None
    city = parts[0] if parts and (len(parts) > 1 or country is None) else None
    return (city[:200] if city else None), country


def headcount(size) -> str | None:
    if not isinstance(size, int) or size <= 0:
        return None
    for top, label in ((10, "1-10"), (50, "11-50"), (200, "51-200"), (500, "201-500")):
        if size <= top:
            return label
    return "500+"


def wanted(item: dict, regions: set[str]) -> bool:
    if item.get("status") != "Active" or not item.get("isHiring") or item.get("nonprofit"):
        return False
    if not str(item.get("website") or "").startswith(("http://", "https://")) or not item.get("name"):
        return False
    return not regions or bool(regions & {r.lower() for r in item.get("regions") or []})


def fields(item: dict, label: str, when: date) -> dict:
    city, country = place(item.get("all_locations"))
    industries = [i for i in item.get("industries") or [] if i]
    return {
        "name": str(item["name"])[:200], "website": str(item["website"])[:1000], "city": city, "country": country,
        "sector": " / ".join(industries[:2])[:200] or None, "funding_stage": "Seed",
        "funding_announced_on": when, "investors": f"Y Combinator ({label})",
        "description": (item.get("one_liner") or item.get("long_description") or "")[:500] or None,
        "headcount": headcount(item.get("team_size")), "logo_url": (item.get("small_logo_thumb_url") or "")[:1000] or None,
        "careers_url": f"{item['url'].rstrip('/')}/jobs"[:1000] if str(item.get("url") or "").startswith("https://") else None,
    }


def due(db: Session, now: datetime | None = None) -> bool:
    if os.environ.get("YC_IMPORT", "true").lower() in ("0", "false", "no"):
        return False
    last = db.scalar(select(SearchRun.started_at).where(SearchRun.kind == "yc", SearchRun.status == "termine")
                     .order_by(SearchRun.id.desc()).limit(1))
    if last is None:
        return True
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - last >= EVERY - timedelta(hours=2)  # même heure chaque semaine


def import_recent(db: Session, fetch=fetch_batch, today: date | None = None, months: int | None = None) -> dict:
    """Importe les promotions récentes ; enregistre le passage. Une promotion illisible n'arrête pas les autres."""
    from . import services
    from .agent_api import CompanyIndex

    months = months or int(os.environ.get("YC_MONTHS", "24"))
    regions = {r.strip().lower() for r in os.environ.get("YC_REGIONS", "").split(",") if r.strip()}
    run = SearchRun(kind="yc", status="en_cours", details={}, jobs_seen=0, jobs_added=0, jobs_duplicates=0,
                    jobs_closed=0, companies_checked=0, sources_added=0)
    db.add(run)
    db.commit()
    stats = {"batches": 0, "created": 0, "completed": 0, "skipped": 0}
    errors: list[str] = []
    index = CompanyIndex(db)
    for slug, label, when in batches(today or date.today(), months):
        try:
            items = fetch(slug)
        except (httpx.HTTPError, ValueError) as exc:
            errors.append(f"{label} : {type(exc).__name__}")
            continue
        if not items:
            continue
        stats["batches"] += 1
        for item in items:
            if not wanted(item, regions):
                stats["skipped"] += 1
                continue
            data = fields(item, label, when)
            existing = index.find(data["name"], data["website"])
            if existing is None:
                company = Company(**data, slug=services.slugify(db, data["name"]))
                db.add(company)
                db.flush()
                index.add(company)
                stats["created"] += 1
            elif filled := [k for k, v in data.items() if v not in (None, "") and getattr(existing, k) in (None, "")]:
                for k in filled:
                    setattr(existing, k, data[k])
                stats["completed"] += 1
        db.commit()
    run.status, run.finished_at = "termine", datetime.now(UTC)
    run.companies_checked = stats["created"] + stats["completed"]
    run.details = {**stats, "errors": errors}
    run.summary = (f"Import YC : {stats['created']} entreprises ajoutées, {stats['completed']} complétées "
                   f"({stats['batches']} promotions)")
    db.commit()
    return stats
