"""Lecture des offres via les API publiques des ATS (docs/processus-recherche.md, §3-4).

- fetch_postings : liste ACTUELLE des offres d'une entreprise (titre, lien, lieu, mode, salaire, service,
  description complète en texte, date de publication).
- check_company : compare aux offres de Mire -> listées (ouverture vérifiée), absentes (fermées), nouvelles.
- detect_ats : retrouve l'ATS et l'identifiant (slug) d'une entreprise, d'après son URL carrières / site, puis en
  testant des identifiants probables. Une détection n'est retenue que si le nom de l'entreprise apparaît dans
  ses offres (pour ne pas confondre avec une homonyme).
Garde-fous : identifiant strictement validé avant de construire l'URL ; une liste vide ou une erreur ne ferme
jamais rien (identifiant probablement faux).

YC (page « Jobs » d'une entreprise sur ycombinator.com, autorisée par son robots.txt) : la liste des offres est
dans le JSON de la page, sans description ; complete_postings va chercher la description sur la page de chaque
offre, seulement pour les offres que Mire ne connaît pas encore, YC_DETAILS_PER_PASS au plus par entreprise et
par passage. À la détection, YC n'est essayé qu'en dernier (un vrai ATS donne les descriptions d'un coup) et
jamais avec un identifiant deviné.
"""

import html
import json
import logging
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .dedup import normalize_url, title_key
from .models import Company, Job
from .net import TLS_CONTEXT

log = logging.getLogger("mire.ats")

SUPPORTED = ("ashby", "lever", "greenhouse", "recruitee", "teamtailor", "yc", "personio", "workable", "gem")
# ATS dont on devine l'identifiant depuis le nom (pas YC : une requête par entreprise sur ycombinator.com pour rien)
GUESSABLE = ("ashby", "lever", "greenhouse", "recruitee", "teamtailor")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
TIMEOUT = 15
DESCRIPTION_CHARS = 20_000
YC_HOST = "https://www.ycombinator.com"
YC_DETAILS_PER_PASS = 40


@dataclass
class Posting:
    ats_job_id: str
    title: str
    url: str | None = None
    location: str | None = None
    published_on: date | None = None
    description: str | None = None
    work_mode: str | None = None  # sur_site | hybride | remote
    salary: str | None = None
    department: str | None = None


@dataclass
class CheckResult:
    company_id: int
    ats: str | None
    listed: int = 0
    verified: list[int] = field(default_factory=list)  # job_id
    closed: list[int] = field(default_factory=list)
    new_postings: list[Posting] = field(default_factory=list)
    error: str | None = None
    board_gone: bool = False  # tableau introuvable (404) : ATS à redétecter


class ATSError(Exception):
    pass


class BoardNotFound(ATSError):
    """Tableau d'offres absent (404) : l'entreprise a changé d'ATS ou d'identifiant."""


# --- Conversion -----------------------------------------------------------------------------


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr", "section"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(value: str | None) -> str | None:
    """HTML (éventuellement échappé, cas de Greenhouse) -> texte lisible."""
    if not value:
        return None
    if "&lt;" in value:
        value = html.unescape(value)
    parser = _Text()
    parser.feed(value)
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
    return text[:DESCRIPTION_CHARS] or None


def _date(value) -> date | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, int | float):  # millisecondes (Lever)
            return datetime.fromtimestamp(value / 1000, UTC).date()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" UTC", "+00:00")).date()
    except (ValueError, OSError):
        return None


WORK_MODES = {"onsite": "sur_site", "on-site": "sur_site", "hybrid": "hybride", "remote": "remote"}


def _mode(value: str | None, location: str | None = None) -> str | None:
    key = (value or "").strip().lower().replace("_", "")
    if key in WORK_MODES:
        return WORK_MODES[key]
    if location and re.search(r"\bremote\b|t[ée]l[ée]travail", location, re.IGNORECASE):
        return "remote"
    return None


def _range(r: dict | None) -> str | None:
    if not r or not (r.get("min") or r.get("max")):
        return None
    cur = r.get("currency") or ""
    lo, hi = r.get("min"), r.get("max")
    return f"{lo or '?'}-{hi or '?'} {cur}".strip()


# --- Lecture des tableaux d'offres ------------------------------------------------------------


def board_url(ats: str, slug: str) -> str:
    if ats not in SUPPORTED:
        raise ATSError(f"ATS non pris en charge pour la lecture automatique : {ats}")
    if not slug or not SLUG.match(slug):
        raise ATSError("Identifiant ATS invalide")
    return {
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
        "lever": f"https://api.lever.co/v0/postings/{slug}?mode=json",
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
        "recruitee": f"https://{slug}.recruitee.com/api/offers/",
        "teamtailor": f"https://{slug}.teamtailor.com/jobs.rss",
        "yc": f"{YC_HOST}/companies/{slug}/jobs",
        "personio": f"https://{slug}.jobs.personio.de/xml?language=en",
        "workable": f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
        "gem": f"https://api.gem.com/job_board/v0/{slug}/job_posts/",
    }[ats]


def parse_personio(xml_text: str, slug: str | None) -> list[Posting]:
    """Flux XML public Personio (`<slug>.jobs.personio.de/xml`) -> offres, description comprise."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise ATSError("Flux Personio illisible") from None
    out = []
    for pos in root.iter("position"):
        pid = (pos.findtext("id") or "").strip()
        offices = [pos.findtext("office") or ""] + [o.text or "" for o in pos.iter("office")][1:]
        location = " | ".join(dict.fromkeys(o.strip() for o in offices if o and o.strip())) or None
        parts = ["\n".join(filter(None, [(d.findtext("name") or "").strip(), html_to_text(d.findtext("value"))]))
                 for d in pos.iter("jobDescription")]
        facts = [f"{label}: {value}" for label, value in (
            ("Seniority", pos.findtext("seniority")), ("Years of experience", pos.findtext("yearsOfExperience")),
            ("Schedule", pos.findtext("schedule")), ("Employment type", pos.findtext("employmentType"))) if value]
        description = "\n\n".join(p for p in [*parts, "\n".join(facts)] if p)
        out.append(Posting(
            pid, (pos.findtext("name") or "").strip(),
            f"https://{slug}.jobs.personio.de/job/{pid}" if slug and pid else None, location,
            _date(pos.findtext("createdAt")), description=description[:DESCRIPTION_CHARS] or None,
            work_mode=_mode(None, location), department=(pos.findtext("department") or "").strip() or None,
        ))
    return [p for p in out if p.ats_job_id and p.title]


# --- YC : JSON de la page (Inertia, attribut data-page) ---------------------------------------------

DATA_PAGE = re.compile(r'data-page="([^"]*)"')
AGO = re.compile(r"(\d+|an?|one)\s+(minute|hour|day|week|month|year)s?", re.I)
AGO_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}


def _yc_props(page: str) -> dict:
    m = DATA_PAGE.search(page or "")
    if not m:
        raise ATSError("Page YC illisible")
    props = json.loads(html.unescape(m[1])).get("props")  # ValueError si le JSON est abîmé
    if not isinstance(props, dict):
        raise ATSError("Page YC illisible")
    return props


def _ago(value, today: date | None = None) -> date | None:
    """« 10 months », « about 1 year », « 3 days » (ancienneté affichée par YC) -> date approximative."""
    m = AGO.search(str(value or ""))
    if not m:
        return None
    n = 1 if m[1].lower() in ("a", "an", "one") else int(m[1])
    return (today or date.today()) - timedelta(days=n * AGO_DAYS[m[2].lower()])


def parse_yc(page: str) -> list[Posting]:
    """Page « Jobs » d'une entreprise YC -> offres (sans description : voir complete_postings)."""
    out = []
    for j in _yc_props(page).get("jobPostings") or []:
        path = str(j.get("url") or "")
        if not j.get("id") or not path.startswith("/companies/"):
            continue
        out.append(Posting(
            str(j["id"]), (j.get("title") or "").strip(), YC_HOST + path, j.get("location") or None,
            _ago(j.get("createdAt")), work_mode=_mode(None, j.get("location")), salary=j.get("salaryRange") or None,
            department=j.get("prettyRole") or None,
        ))
    return [p for p in out if p.title]


def yc_description(page: str) -> str | None:
    """Page d'une offre YC -> description (markdown) suivie des critères affichés par YC."""
    job = _yc_props(page).get("job") or {}
    skills = [s.get("name") if isinstance(s, dict) else s for s in job.get("skills") or []]
    facts = [f"{label}: {value}" for label, value in (
        ("Type", job.get("type")), ("Minimum experience", job.get("minExperience")), ("Visa", job.get("visa")),
        ("Skills", ", ".join(str(s) for s in skills if s)), ("Equity", job.get("equityRange")),
    ) if value]
    text = "\n\n".join(filter(None, [(job.get("description") or "").strip(), "\n".join(facts)]))
    return text[:DESCRIPTION_CHARS] or None


def complete_postings(ats_name: str | None, postings: list[Posting], known: set[str] | frozenset = frozenset(),
                      client: httpx.Client | None = None, limit: int = YC_DETAILS_PER_PASS) -> None:
    """Complète la description des offres que l'ATS ne donne qu'offre par offre (YC), hors offres déjà connues
    (`known` : ats_job_id). Une page illisible laisse la description vide (l'offre sera reprise au passage suivant)."""
    if ats_name != "yc":
        return
    todo = [p for p in postings if p.description is None and p.ats_job_id not in known
            and (p.url or "").startswith(YC_HOST + "/companies/")][:limit]
    if not todo:
        return
    own = client is None
    client = client or _client()
    try:
        for p in todo:
            try:
                resp = client.get(p.url)
                resp.raise_for_status()
                p.description = yc_description(resp.text)
            except (httpx.HTTPError, ValueError, ATSError) as exc:
                log.info("Description YC %s : %s", p.url, type(exc).__name__)
    finally:
        if own:
            client.close()


TT = "{https://teamtailor.com/locations}"
TT_MODES = {"fully": "remote", "full": "remote", "hybrid": "hybride", "temporary": "remote", "none": "sur_site",
            "no": "sur_site", "onsite": "sur_site"}


def parse_teamtailor(xml_text: str) -> list[Posting]:
    """Flux RSS Teamtailor -> offres (la description complète est dans le flux)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise ATSError("Flux Teamtailor illisible") from None
    out = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        pub = item.findtext("pubDate")
        try:
            published = parsedate_to_datetime(pub).date() if pub else None
        except (TypeError, ValueError):
            published = None
        places = [", ".join(filter(None, [loc.findtext(f"{TT}city"), loc.findtext(f"{TT}country")]))
                  for loc in item.iter(f"{TT}location")]
        status = (item.findtext("remoteStatus") or "").strip().lower()
        out.append(Posting(
            (item.findtext("guid") or link).strip(), (item.findtext("title") or "").strip(), link or None,
            " | ".join(dict.fromkeys(p for p in places if p)) or None, published,
            description=html_to_text(item.findtext("description")), work_mode=TT_MODES.get(status),
            department=(item.findtext(f"{TT}department") or "").strip() or None,
        ))
    return [p for p in out if p.title]


def parse_postings(ats: str, data, slug: str | None = None) -> list[Posting]:
    """Réponse de l'ATS (JSON, ou texte XML / HTML pour Teamtailor, Personio, YC) -> offres ouvertes."""
    if ats == "teamtailor":
        return parse_teamtailor(data)
    if ats == "personio":
        return parse_personio(data, slug)
    if ats == "yc":
        return parse_yc(data)
    out: list[Posting] = []
    if ats == "ashby":
        for j in (data or {}).get("jobs", []):
            if j.get("isListed") is False:
                continue
            comp = j.get("compensation") or {}
            out.append(Posting(
                str(j.get("id")), j.get("title") or "", j.get("jobUrl") or j.get("applyUrl"),
                j.get("location") or j.get("locationName"), _date(j.get("publishedAt")),
                description=(j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")) or "")[:DESCRIPTION_CHARS] or None,
                work_mode=_mode(j.get("workplaceType"), j.get("location")),
                salary=comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary"),
                department=j.get("department") or j.get("team"),
            ))
    elif ats == "lever":
        for j in data or []:
            cat = j.get("categories") or {}
            desc = "\n\n".join(filter(None, [j.get("descriptionPlain"), *[
                f"{li.get('text', '')}\n{html_to_text(li.get('content')) or ''}" for li in j.get("lists") or []
            ], j.get("additionalPlain")]))
            out.append(Posting(
                str(j.get("id")), j.get("text") or "", j.get("hostedUrl"), cat.get("location"), _date(j.get("createdAt")),
                description=desc[:DESCRIPTION_CHARS] or None, work_mode=_mode(j.get("workplaceType"), cat.get("location")),
                salary=_range(j.get("salaryRange")), department=cat.get("team") or cat.get("department"),
            ))
    elif ats == "greenhouse":
        for j in (data or {}).get("jobs", []):
            loc = (j.get("location") or {}).get("name")
            deps = j.get("departments") or []
            out.append(Posting(
                str(j.get("id")), j.get("title") or "", j.get("absolute_url"), loc,
                _date(j.get("first_published") or j.get("updated_at")), description=html_to_text(j.get("content")),
                work_mode=_mode(None, loc), department=deps[0].get("name") if deps else None,
            ))
    elif ats == "workable":
        for j in (data or {}).get("jobs", []):
            place = ", ".join(filter(None, [j.get("city"), j.get("country")])) or None
            desc = "\n\n".join(filter(None, [html_to_text(j.get(k)) for k in ("description", "requirements", "benefits")]))
            out.append(Posting(
                str(j.get("shortcode") or ""), j.get("title") or "", j.get("shortlink") or j.get("url"), place,
                _date(j.get("published_on") or j.get("created_at")), description=desc[:DESCRIPTION_CHARS] or None,
                work_mode="remote" if j.get("telecommuting") else _mode(None, place), department=j.get("department"),
            ))
    elif ats == "gem":
        for j in data if isinstance(data, list) else []:
            loc = (j.get("location") or {}).get("name") if isinstance(j.get("location"), dict) else None
            deps = j.get("departments") or []
            out.append(Posting(
                str(j.get("id") or ""), j.get("title") or "", j.get("absolute_url"), loc,
                _date(j.get("first_published_at") or j.get("created_at")),
                description=(j.get("content_plain") or html_to_text(j.get("content")) or "")[:DESCRIPTION_CHARS] or None,
                work_mode=_mode(j.get("location_type"), loc), department=deps[0].get("name") if deps else None,
            ))
    elif ats == "recruitee":
        for j in (data or {}).get("offers", []):
            desc = "\n\n".join(filter(None, [html_to_text(j.get("description")), html_to_text(j.get("requirements"))]))
            mode = "remote" if j.get("remote") else "hybride" if j.get("hybrid") else _mode(None, j.get("location"))
            out.append(Posting(
                str(j.get("id")), j.get("title") or "", j.get("careers_url"), j.get("location"),
                _date(j.get("published_at")), description=desc or None, work_mode=mode,
                salary=_range(j.get("salary")), department=j.get("department"),
            ))
    return [p for p in out if p.title.strip() and p.ats_job_id]


def _client() -> httpx.Client:
    return httpx.Client(verify=TLS_CONTEXT, timeout=TIMEOUT, follow_redirects=False,
                        headers={"User-Agent": "Mire job tracker"})


def fetch_postings(ats: str, slug: str, client: httpx.Client | None = None) -> list[Posting]:
    url = board_url(ats, slug)
    own = client is None
    client = client or _client()
    try:
        resp = client.get(url)
        if resp.status_code == 404:
            raise BoardNotFound("Tableau d'offres introuvable : identifiant ATS à vérifier")
        resp.raise_for_status()
        return parse_postings(ats, resp.text if ats in ("teamtailor", "yc", "personio") else resp.json(), slug)
    except httpx.HTTPError as exc:
        raise ATSError(f"ATS injoignable ({type(exc).__name__})") from None
    except ValueError:
        raise ATSError("Réponse de l'ATS illisible") from None
    finally:
        if own:
            client.close()


# --- Détection de l'ATS -------------------------------------------------------------------------

URL_PATTERNS = [
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9._-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9._-]+)", re.I)),
    ("greenhouse", re.compile(
        r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9._-]+)", re.I)),
    ("recruitee", re.compile(r"//([A-Za-z0-9-]+)\.recruitee\.com", re.I)),
    ("teamtailor", re.compile(r"//([A-Za-z0-9-]+)\.teamtailor\.com", re.I)),
    ("yc", re.compile(r"(?:ycombinator|workatastartup)\.com/companies/([A-Za-z0-9._-]+)", re.I)),
    ("personio", re.compile(r"//([A-Za-z0-9-]+)\.jobs\.personio\.(?:de|com)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9._-]+)", re.I)),
    ("gem", re.compile(r"jobs\.gem\.com/([A-Za-z0-9._-]+)", re.I)),
]
ATS_HOSTS = re.compile(
    r"(ashbyhq\.com|lever\.co|greenhouse\.io|recruitee\.com|teamtailor\.com|ycombinator\.com|workatastartup\.com|"
    r"personio\.de|personio\.com|workable\.com|gem\.com)$",
    re.I)
NOT_SLUGS = {"embed", "api", "js", "jobs", "www", "j"}  # apply.workable.com/j/<code> : une offre, pas un compte
PAGE_BYTES = 2_000_000
# Suffixes génériques retirés du nom (« Genesis AI » -> « genesis ») pour deviner l'identifiant et pour
# reconnaître l'entreprise dans ses offres
GENERIC_WORDS = re.compile(r"\b(sas|sa|inc|ltd|ai|labs?|technologies|tech|hq)\b")


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def ats_links(text: str) -> list[tuple[str, str]]:
    """Tableaux d'offres cités dans un texte (URL, page HTML) : [(ats, slug)], dans l'ordre d'apparition."""
    found = []
    for ats, pattern in URL_PATTERNS:
        for m in pattern.finditer(text or ""):
            if m[1].lower() not in NOT_SLUGS and SLUG.match(m[1]):
                found.append((m.start(), ats, m[1]))
    return list(dict.fromkeys((ats, slug) for _, ats, slug in sorted(found)))


def fetch_page(url: str) -> str:
    """HTML d'une page (site, page carrières) pour y chercher un lien vers l'ATS ; '' si illisible."""
    try:
        with httpx.Client(verify=TLS_CONTEXT, timeout=TIMEOUT, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; Mire job tracker)"}) as client:
            resp = client.get(url)
            if resp.status_code >= 400 or "html" not in resp.headers.get("content-type", "html"):
                return ""
            return resp.text[:PAGE_BYTES]
    except httpx.HTTPError:
        return ""


def slug_candidates(company: Company) -> list[str]:
    name = _ascii(company.name)
    base = GENERIC_WORDS.sub(" ", name)
    words = re.findall(r"[a-z0-9]+", name)
    core = re.findall(r"[a-z0-9]+", base)
    cands = ["".join(words), "-".join(words), "".join(core), "-".join(core)]
    host = urlsplit(company.website if company.website and "://" in company.website else f"https://{company.website or ''}").hostname
    if host:
        cands.append(host.removeprefix("www.").split(".")[0])
    return [c for c in dict.fromkeys(cands) if c and SLUG.match(c)][:5]


def mentions_company(company: Company, postings: list[Posting]) -> bool:
    """Le nom de l'entreprise apparaît-il dans ses offres ? (évite d'importer les offres d'une homonyme)

    Nom complet, ou nom sans suffixe générique (« Genesis AI » -> « genesis ») en mot entier et d'au moins
    4 caractères : les offres disent souvent « Genesis » tout court.
    """
    name = " ".join(_ascii(company.name).split())
    if not postings or not name:
        return False
    core = " ".join(re.findall(r"[a-z0-9]+", GENERIC_WORDS.sub(" ", name)))
    core_re = (re.compile(rf"(?<![a-z0-9]){re.escape(core)}(?![a-z0-9])")
               if core and core != name and len(core.replace(" ", "")) >= 4 else None)
    for p in postings[:50]:
        text = " ".join(_ascii(" ".join(filter(None, [p.title, p.description, p.url]))).split())
        if name in text or (core_re and core_re.search(text)):
            return True
    return False


def detect_ats(company: Company, fetch=fetch_postings, get_page=None) -> tuple[str, str] | None:
    """(ats, slug) trouvé et cohérent avec l'entreprise, sinon None.

    Essais, dans l'ordre : liens d'ATS dans l'URL carrières / le site ; liens d'ATS dans le HTML de ces pages et
    des pages /careers et /jobs du site (bouton « Voir les offres », iframe ou script d'un tableau intégré) ;
    identifiants devinés depuis le nom.
    get_page : lecture des pages (par défaut la vraie, seulement avec le vrai fetch : un test qui simule les ATS
    ne fait aucun appel réseau).
    """
    if get_page is None and fetch is fetch_postings:
        get_page = fetch_page
    urls = [u for u in (company.careers_url, company.website) if u]
    tried: list[tuple[str, str]] = []
    for url in urls:
        tried += ats_links(url)
    if get_page is not None:
        pages = [u if "://" in u else f"https://{u}" for u in urls]
        if company.website:  # pages carrières usuelles : le lien vers l'ATS y est souvent, et pas sur l'accueil
            site = pages[-1].rstrip("/")
            pages += [f"{site}/careers", f"{site}/jobs"]
        for full in dict.fromkeys(pages):
            host = urlsplit(full).hostname or ""
            if host and not ATS_HOSTS.search(host):  # page d'un ATS : déjà couverte par l'URL elle-même
                tried += ats_links(get_page(full))
    for slug in slug_candidates(company):
        for ats in GUESSABLE:
            tried.append((ats, slug))
    # YC en dernier : sa page ne donne pas les descriptions (une requête par offre), un vrai ATS est préférable
    tried = sorted(dict.fromkeys(tried), key=lambda t: t[0] == "yc")
    for ats, slug in tried:
        try:
            postings = fetch(ats, slug)
        except ATSError:
            continue
        if mentions_company(company, postings):
            return ats, slug
    return None


# --- Vérification : ouvertes, fermées, nouvelles ------------------------------------------------


def check_company(db: Session, company: Company, fetch=fetch_postings) -> CheckResult:
    """Compare les offres de Mire à la liste actuelle de l'ATS (sans commit).

    Les offres listées complètent les champs vides des postes correspondants (description, mode, salaire…).
    """
    result = CheckResult(company_id=company.id, ats=company.ats)
    if not company.ats or not company.ats_slug:
        result.error = "Renseignez l'ATS et son identifiant (slug) de l'entreprise"
        return result
    try:
        postings = fetch(company.ats, company.ats_slug)
    except ATSError as exc:
        result.error, result.board_gone = str(exc), isinstance(exc, BoardNotFound)
        return result
    now = datetime.now(UTC)
    company.last_checked_at = now
    result.listed = len(postings)
    by_id = {p.ats_job_id: p for p in postings}
    by_url = {k: p for p in postings if (k := normalize_url(p.url))}
    by_title = {k: p for p in postings if (k := title_key(p.title))}
    matched: set[str] = set()
    jobs = db.scalars(select(Job).where(Job.company_id == company.id)).all()
    for job in jobs:
        p = (by_id.get(job.ats_job_id or "") or by_url.get(job.url_key or "") or by_title.get(job.title_key or ""))
        if p is not None:
            matched.add(p.ats_job_id)
            job.ats_job_id = job.ats_job_id or p.ats_job_id
            job.verified_open_at = now
            job.closed_at = None  # republiée le cas échéant
            fill_from_posting(job, p)
            result.verified.append(job.id)
        elif job.closed_at is None and postings:
            # Absente de la liste actuelle : fermée. Liste vide -> on ne ferme rien (slug probablement faux).
            job.closed_at = now
            result.closed.append(job.id)
    result.new_postings = [p for p in postings if p.ats_job_id not in matched]
    return result


def fill_from_posting(job: Job, p: Posting) -> None:
    """Complète les champs VIDES d'un poste à partir de l'offre listée (jamais d'écrasement)."""
    for attr, value in (("summary", p.description), ("work_mode", p.work_mode), ("salary", p.salary),
                        ("published_on", p.published_on), ("location", p.location), ("category", p.department)):
        if value and not getattr(job, attr):
            setattr(job, attr, value[:200] if isinstance(value, str) and attr in ("salary", "location", "category") else value)
