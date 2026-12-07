"""Trois processus : découverte (ATS proposé par l'agent, testé par Mire), collecte quotidienne (sans LLM),
pertinence par utilisateur (pré-filtre gratuit avant Gemini). Aucun appel réseau."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app import ats, collector
from app.assessments import assess_user, hard_exclusion
from app.models import Company, Job, SearchRun
from app.profile import ProfileData

# --- Lecture des ATS : descriptions, mode, salaire ---------------------------------------------


def test_parse_rich_fields():
    [a] = ats.parse_postings("ashby", {"jobs": [{
        "id": "1", "title": "Platform Engineer", "jobUrl": "u", "location": "Paris", "workplaceType": "Hybrid",
        "descriptionPlain": "Kubernetes, ArgoCD", "department": "Engineering",
        "compensation": {"compensationTierSummary": "€70K – €90K"}, "publishedAt": "2026-11-02T10:00:00Z"}]})
    assert (a.work_mode, a.salary, a.department, a.description) == ("hybride", "€70K – €90K", "Engineering",
                                                                    "Kubernetes, ArgoCD")
    [g] = ats.parse_postings("greenhouse", {"jobs": [{
        "id": 7, "title": "SRE", "location": {"name": "Remote - Europe"}, "departments": [{"name": "Infra"}],
        "content": "&lt;p&gt;Nous &lt;strong&gt;recrutons&lt;/strong&gt;&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Terraform&lt;/li&gt;&lt;/ul&gt;"}]})
    assert g.description == "Nous recrutons\n\n- Terraform" and g.work_mode == "remote" and g.department == "Infra"
    [l] = ats.parse_postings("lever", [{
        "id": "x", "text": "Backend", "workplaceType": "onsite", "descriptionPlain": "Intro",
        "lists": [{"text": "Stack", "content": "<li>Python</li>"}], "salaryRange": {"min": 60000, "max": 80000, "currency": "EUR"},
        "categories": {"location": "Paris", "team": "Tech"}}])
    assert l.work_mode == "sur_site" and l.salary == "60000-80000 EUR" and "Python" in l.description


# --- Détection de l'ATS -------------------------------------------------------------------------


def boards(mapping):
    """Faux ATS : {(ats, slug): [Posting…]} ; tout le reste répond 404."""
    calls = []

    def fetch(kind, slug):
        calls.append((kind, slug))
        if (kind, slug) not in mapping:
            raise ats.ATSError("introuvable")
        return mapping[(kind, slug)]

    fetch.calls = calls
    return fetch


def posting(id_, title, desc="Rejoignez Tsuga", **kw):
    return ats.Posting(id_, title, f"https://x/{id_}", kw.pop("location", "Paris"), kw.pop("published_on", None),
                       description=desc, **kw)


def test_detect_from_careers_url_and_guess():
    tsuga = Company(name="Tsuga", slug="tsuga", careers_url="https://jobs.lever.co/tsuga-io")
    fetch = boards({("lever", "tsuga-io"): [posting("1", "Backend engineer")]})
    assert ats.detect_ats(tsuga, fetch) == ("lever", "tsuga-io")
    # Sans URL : identifiants devinés à partir du nom / domaine
    remanence = Company(name="Remanence AI", slug="r", website="https://remanence.ai")
    fetch = boards({("ashby", "remanence"): [posting("1", "MTS", desc="At Remanence AI we build agents")]})
    assert ats.detect_ats(remanence, fetch) == ("ashby", "remanence")


def test_detect_refuses_homonym_board():
    nabla = Company(name="Nabla", slug="nabla")
    fetch = boards({("ashby", "nabla"): [posting("1", "Engineer", desc="Join Acme Corp")]})
    assert ats.detect_ats(nabla, fetch) is None


# --- Collecte quotidienne ----------------------------------------------------------------------------


def test_collect_company_imports_all_and_closes(db, catalog):
    acme = catalog["acme"]
    acme.ats, acme.ats_slug = "ashby", "acme"
    db.commit()
    today = date.today()
    fetch = boards({("ashby", "acme"): [
        posting("a1", "Backend Engineer", desc="Acme backend"),  # déjà connue (titre)
        posting("a2", "Account Executive", desc="Acme sales", department="Sales"),  # ajoutée (le tri est par utilisateur)
        posting("a3", "Platform Engineer", desc="Acme platform", work_mode="hybride", salary="70-90 k€",
                published_on=today - timedelta(days=3)),
        posting("a4", "Offre ancienne encore ouverte", published_on=today - timedelta(days=120)),
    ]})
    stats = collector.collect_company(db, acme, fetch)
    db.commit()
    # Une offre encore listée par l'ATS est ouverte, quelle que soit sa date : ajoutée (ex. Lithosquare)
    assert stats["verified"] == 1 and stats["closed"] == 1 and len(stats["added"]) == 3
    platform = db.scalar(select(Job).where(Job.title == "Platform Engineer"))
    assert (platform.summary, platform.work_mode, platform.salary, platform.source) == (
        "Acme platform", "hybride", "70-90 k€", "ATS ashby")
    assert platform.verified_open_at is not None
    backend = catalog["jobs"][0]
    db.refresh(backend)
    assert backend.summary == "Acme backend"  # champ vide complété
    assert db.get(Job, catalog["jobs"][1].id).closed_at is not None  # Frontend absente de la liste
    # Deuxième collecte : aucun doublon
    again = collector.collect_company(db, acme, fetch)
    assert again["added"] == [] and again["verified"] == 4


def test_detection_is_throttled_weekly(db):
    company = Company(name="Inconnue", slug="inconnue")
    db.add(company)
    db.commit()
    fetch = boards({})
    first = collector.collect_company(db, company, fetch)
    assert first["error"] == "ATS introuvable automatiquement" and fetch.calls
    calls = len(fetch.calls)
    second = collector.collect_company(db, company, fetch)
    assert "cette semaine" in second["error"] and len(fetch.calls) == calls  # pas de nouvel essai
    later = collector.collect_company(db, company, fetch, now=datetime.now(UTC) + timedelta(days=8))
    assert later["error"] == "ATS introuvable automatiquement"


def test_collect_all_records_a_run(db, catalog, monkeypatch):
    acme = catalog["acme"]
    acme.ats, acme.ats_slug = "lever", "acme"
    db.commit()
    fetch = boards({("lever", "acme"): [posting("l1", "Data Platform Engineer", desc="Acme data")]})
    run = collector.collect_all(db, fetch=fetch, detect=lambda c, f: None)
    assert run.kind == "collecte" and run.status == "termine" and run.jobs_added == 1 and run.companies_checked == 2
    assert run.details["jobs_added"] and any("Globex" in e for e in run.details["errors"])
    assert db.scalar(select(SearchRun)).summary.startswith("Collecte : 2 entreprises, 1 offres ajoutées")


def test_collect_all_reads_boards_in_parallel_once(db, monkeypatch):
    """Lecture réseau en parallèle (fils), écritures en base séquentielles ; chaque tableau lu une seule fois."""
    import threading

    monkeypatch.setattr(collector, "COLLECT_CHUNK", 3)  # plusieurs paquets
    names = [f"Boite{i}" for i in range(7)]
    db.add_all([Company(name=n, slug=n.lower(), ats="ashby", ats_slug=n.lower()) for n in names[:6]])
    db.add(Company(name="Boite6", slug="boite6", website="https://boite6.com"))  # ATS à détecter
    db.commit()
    threads = set()
    fake = boards({**{("ashby", n.lower()): [posting(f"{n}-1", "Backend Engineer", desc=f"{n} backend")]
                      for n in names}})

    def fetch(kind, slug):
        threads.add(threading.current_thread().name)
        return fake(kind, slug)

    run = collector.collect_all(db, fetch=fetch, detect=lambda c, f: ("ashby", "boite6") if c.name == "Boite6"
                                else None, concurrency=4)
    assert run.status == "termine" and run.jobs_added == 7 and run.companies_checked == 7
    assert sorted(fake.calls) == sorted(set(fake.calls))  # aucun tableau relu en séquentiel
    assert any(t.startswith("mire-collect") for t in threads)
    assert db.scalar(select(Company).where(Company.name == "Boite6")).ats_slug == "boite6"


def test_next_run_at_is_tomorrow_after_the_hour():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    nxt = collector.next_run_at(now, "06:30")
    assert nxt > now and nxt - now < timedelta(days=1)


# --- Pertinence : pré-filtre gratuit ---------------------------------------------------------------


@pytest.mark.parametrize("title, category, excluded", [
    ("Account Executive", None, True),
    ("Senior Marketing Manager", None, True),
    ("Talent Acquisition Partner", None, True),
    ("Product Designer", None, True),
    ("Sales Engineer", None, False),  # technique : laissé à l'évaluation
    ("Platform Engineer", "Sales", False),
    ("Chief of Staff", None, True),
    ("Office Manager", "People", True),
    ("Business Analyst", "Sales", True),
])
def test_role_prefilter(title, category, excluded):
    data = ProfileData.model_validate({"preferences": {"roles": ["Platform engineer"]}})
    job = Job(company=Company(name="X", slug="x"), title=title, category=category)
    assert (hard_exclusion(job, data) is not None) == excluded


def test_role_prefilter_respects_wanted_roles():
    data = ProfileData.model_validate({"preferences": {"roles": ["Product manager"]}})
    assert hard_exclusion(Job(company=Company(name="X", slug="x"), title="Senior Product Manager"), data) is None


@pytest.mark.parametrize("location, mode, excluded", [
    ("San Francisco, CA", None, True),
    ("London", None, True),
    ("New York", "remote", False),
    ("Paris, France", None, False),
    ("Remote - Europe", None, False),
    (None, None, False),
])
def test_location_prefilter(location, mode, excluded):
    data = ProfileData.model_validate({"preferences": {"locations": ["Paris"]}})
    job = Job(company=Company(name="X", slug="x"), title="Platform Engineer", location=location, work_mode=mode)
    assert (hard_exclusion(job, data) is not None) == excluded


def test_prefilter_saves_gemini_calls(db, alice, catalog, as_user, fake_llm):
    as_user(alice).patch("/api/profile", json={"skills": [{"name": "Python"}], "preferences": {"locations": ["Paris"]}})
    acme = catalog["acme"]
    db.add_all([Job(company=acme, title="Account Executive"), Job(company=acme, title="SRE", location="Austin, TX")])
    db.commit()
    assess_user(db, alice, fake_llm)
    sent = {j["titre"] for call in fake_llm.eval_calls for j in call["jobs"]}
    assert sent == {"Backend Engineer", "Frontend Engineer", "Data Engineer"}  # pré-filtrées : jamais envoyées


# --- Découverte : ATS proposé par l'agent, testé par Mire ------------------------------------------


def test_agent_ats_probe(db, catalog, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("AGENT_TOKEN", "t")
    client = TestClient(app, headers={"Authorization": "Bearer t"})
    acme = catalog["acme"]
    acme.ats, acme.ats_slug = "lever", "acme-old"
    db.commit()
    fake = boards({("ashby", "acme"): [posting("1", "Engineer", desc="Join Acme")],
                   ("ashby", "other"): [posting("2", "Engineer", desc="Join Globex")]})
    monkeypatch.setattr(ats, "fetch_postings", fake)

    assert client.post(f"/api/agent/companies/{acme.id}/ats", json={"ats": "ashby", "slug": "nope"}).json()["ok"] is False
    homonym = client.post(f"/api/agent/companies/{acme.id}/ats", json={"ats": "ashby", "slug": "other"}).json()
    assert homonym["ok"] is False and "pas être celui" in homonym["error"]
    # L'ancien identifiant (lever/acme-old) ne fonctionne pas : remplacé
    ok = client.post(f"/api/agent/companies/{acme.id}/ats", json={"ats": "ashby", "slug": "acme"}).json()
    assert ok["ok"] is True and ok["postings"] == 1
    db.refresh(acme)
    assert (acme.ats, acme.ats_slug) == ("ashby", "acme")
    # Un ATS fonctionnel n'est pas remplacé
    fake2 = boards({("ashby", "acme"): [posting("1", "Engineer", desc="Join Acme")],
                    ("lever", "acme"): [posting("3", "Engineer", desc="Join Acme")]})
    monkeypatch.setattr(ats, "fetch_postings", fake2)
    keep = client.post(f"/api/agent/companies/{acme.id}/ats", json={"ats": "lever", "slug": "acme"}).json()
    assert keep["ok"] is False and "déjà enregistré" in keep["error"]


def test_interrupted_collection_is_marked_and_caught_up(db):
    from app.db import SessionLocal

    db.add(SearchRun(kind="collecte", status="en_cours", details={}, jobs_seen=0, jobs_added=0, jobs_duplicates=0,
                     jobs_closed=0, companies_checked=0, sources_added=0))
    db.commit()
    c = collector.DailyCollector(SessionLocal)
    assert c._due_at_startup() is True  # aucune collecte terminée : rattrapage
    db.expire_all()
    assert db.scalar(select(SearchRun)).status == "echec"


def test_lenient_evaluation_parsing():
    from app.assessments import EvaluationBatch

    batch = EvaluationBatch.model_validate({"evaluations": [
        {"job_id": 1, "competences": 3, "stade": 2.0, "ownership": 1.5, "ia_concrete": 1, "xp": 1, "references": 0.5,
         "adjustment_reason": "x" * 400, "why": "y" * 500},
        {"job_id": "pas un nombre"},  # invalide : ignoré seul
        {"job_id": 3, "competences": 0.5, "stade": 0.5, "ownership": 0.5, "ia_concrete": 0.5, "xp": 0.5, "references": 0.5},
    ]})
    first = batch.evaluations[0]
    assert (first.competences, first.stade, first.ownership) == (1.0, 1.0, 0.75)  # points -> 0-1
    assert len(first.adjustment_reason) == 200 and len(first.why) == 300
    assert [e.job_id for e in batch.evaluations] == [1, 3]


def test_villejuif_is_not_abroad():
    data = ProfileData.model_validate({"preferences": {"locations": ["Paris"]}})
    job = Job(company=Company(name="X", slug="x"), title="Platform Engineer", location="Villejuif")
    assert hard_exclusion(job, data) is None


def test_agent_ats_refuses_empty_board(db, catalog, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("AGENT_TOKEN", "t")
    client = TestClient(app, headers={"Authorization": "Bearer t"})
    monkeypatch.setattr(ats, "fetch_postings", boards({("lever", "acme"): []}))
    out = client.post(f"/api/agent/companies/{catalog['acme'].id}/ats", json={"ats": "lever", "slug": "acme"}).json()
    assert out["ok"] is False and "vide" in out["error"]
    db.refresh(catalog["acme"])
    assert catalog["acme"].ats is None


TEAMTAILOR_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:tt="https://teamtailor.com/locations"><channel><title>Spiko</title>
<item><title>Platform Engineer</title>
<description>&lt;h4&gt;Mission&lt;/h4&gt;&lt;ul&gt;&lt;li&gt;Kubernetes&lt;/li&gt;&lt;/ul&gt;</description>
<pubDate>Tue, 03 Nov 2026 18:16:56 +0100</pubDate><link>https://spiko.teamtailor.com/jobs/1-platform-engineer</link>
<remoteStatus>hybrid</remoteStatus><guid>g-1</guid>
<tt:locations><tt:location><tt:name>Paris</tt:name><tt:city>Paris</tt:city><tt:country>France</tt:country></tt:location></tt:locations>
<tt:department>Engineering</tt:department></item>
<item><title>Sales Lead</title><link>https://spiko.teamtailor.com/jobs/2</link><remoteStatus>none</remoteStatus><guid>g-2</guid></item>
</channel></rss>"""


def test_teamtailor_rss_parsing_and_fetch():
    import httpx
    import pytest

    posts = ats.parse_postings("teamtailor", TEAMTAILOR_RSS)
    first = posts[0]
    assert (first.ats_job_id, first.title, first.location, first.work_mode, first.department) == (
        "g-1", "Platform Engineer", "Paris, France", "hybride", "Engineering")
    assert str(first.published_on) == "2026-11-03" and "Kubernetes" in first.description
    assert posts[1].work_mode == "sur_site" and posts[1].location is None
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=TEAMTAILOR_RSS)))
    assert len(ats.fetch_postings("teamtailor", "spiko", client=client)) == 2
    with pytest.raises(ats.ATSError):
        ats.parse_postings("teamtailor", "<html>pas du xml")


def test_detect_teamtailor_from_careers_url():
    company = Company(name="Spiko", slug="spiko", careers_url="https://spiko.teamtailor.com/jobs")
    fetch = boards({("teamtailor", "spiko"): [posting("g-1", "Platform Engineer", desc="Spiko builds money market funds")]})
    assert ats.detect_ats(company, fetch) == ("teamtailor", "spiko")


def test_bulk_companies(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("AGENT_TOKEN", "t")
    client = TestClient(app, headers={"Authorization": "Bearer t"})
    run_id = client.post("/api/agent/runs", json={"kind": "decouverte"}).json()["run_id"]
    payload = {"run_id": run_id, "companies": [
        {"name": "Alpha", "website": "alpha.io", "funding_stage": "Seed", "funding_amount_meur": 4},
        {"name": "Beta", "website": "beta.ai", "funding_stage": "Série A"},
    ]}
    first = client.post("/api/agent/companies/bulk", json=payload).json()
    assert (first["created"], first["existing"]) == (2, 0)
    again = client.post("/api/agent/companies/bulk", json={"companies": [
        {"name": "alpha", "website": "alpha.io", "city": "Paris"}, {"name": "Gamma", "website": "gamma.fr"}]}).json()
    assert (again["created"], again["existing"]) == (1, 1)
    assert again["companies"][0]["completed"] == ["city"]
    assert db.scalar(select(Company).where(Company.name == "Alpha")).funding_stage == "Seed"
    assert client.post("/api/agent/companies/bulk", json={"companies": []}).status_code == 422


def test_detection_accepts_name_without_generic_suffix():
    """« Genesis AI » : offres signées « Genesis » ; le tableau ashby/genesis est reconnu."""
    genesis = Company(name="Genesis AI", slug="genesis-ai", website="https://genesis-ai.company",
                      careers_url="https://jobs.ashbyhq.com/genesis-ai")
    fetch = boards({("ashby", "genesis"): [posting("1", "Robotics engineer", desc="At Genesis, we build robots")]})
    assert ats.detect_ats(genesis, fetch) == ("ashby", "genesis")
    # Nom court trop générique : pas de rapprochement sur un mot de moins de 4 lettres
    h = Company(name="H AI", slug="h-ai")
    assert ats.mentions_company(h, [posting("1", "Engineer", desc="h is great")]) is False
    # Homonyme : le nom n'apparaît pas -> refusé
    assert ats.mentions_company(genesis, [posting("1", "Engineer", desc="Join Genesys Cloud")]) is False


def test_detection_reads_ats_link_in_careers_page():
    mistral = Company(name="Mistral", slug="mistral", website="https://mistral.example",
                      careers_url="https://mistral.example/careers")
    pages = {"https://mistral.example/careers": '<a href="https://jobs.lever.co/mistral-hq/123">Postuler</a>',
             "https://mistral.example": ""}
    fetch = boards({("lever", "mistral-hq"): [posting("1", "Engineer", desc="Join Mistral")]})
    assert ats.detect_ats(mistral, fetch, get_page=lambda url: pages.get(url, "")) == ("lever", "mistral-hq")
    embed = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>'
    assert ats.ats_links(embed) == [("greenhouse", "acmecorp")]


# --- YC : page « Jobs » d'une entreprise, descriptions offre par offre ---------------------------------


def yc_page(component: str, props: dict) -> str:
    """Page YC minimale : JSON Inertia échappé dans l'attribut data-page (comme sur ycombinator.com)."""
    import html
    import json

    data = html.escape(json.dumps({"component": component, "props": props}), quote=True)
    return f'<html><body><div id="app" data-page="{data}"></div></body></html>'


YC_BOARD = yc_page("WaasShowJobsPage", {"company": {"slug": "happyrobot", "name": "HappyRobot"}, "jobPostings": [
    {"id": 89409, "title": "Strategy & Operations", "url": "/companies/happyrobot/jobs/zPohQWs-strategy-operations",
     "location": "Madrid, MD, ES / Remote (Madrid, MD, ES)", "salaryRange": "€45K - €65K", "prettyRole": "Operations",
     "createdAt": "10 months"},
    {"id": 90001, "title": "Forward Deployed Engineer", "url": "/companies/happyrobot/jobs/abc-fde",
     "location": "San Francisco, CA, US", "createdAt": "3 days"},
    {"id": 90002, "title": "Lien externe", "url": "https://ailleurs.example/job"},  # ignorée : pas une page YC
]})


def yc_job(description: str) -> str:
    return yc_page("WaasShowJobPage", {"job": {
        "description": description, "type": "Full-time", "minExperience": "3+ years", "visa": "US citizen/visa only",
        "skills": [{"name": "Python"}, "Go"], "equityRange": ""}})


def test_yc_board_parsing_and_descriptions():
    import httpx

    posts = ats.parse_postings("yc", YC_BOARD)
    assert [p.ats_job_id for p in posts] == ["89409", "90001"]
    first = posts[0]
    assert first.url == "https://www.ycombinator.com/companies/happyrobot/jobs/zPohQWs-strategy-operations"
    assert (first.title, first.salary, first.department, first.work_mode) == (
        "Strategy & Operations", "€45K - €65K", "Operations", "remote")
    assert first.description is None and first.published_on == date.today() - timedelta(days=300)
    assert ats.board_url("yc", "happyrobot") == "https://www.ycombinator.com/companies/happyrobot/jobs"
    with pytest.raises(ats.ATSError):
        ats.parse_postings("yc", "<html>sans données</html>")

    pages = {"/companies/happyrobot/jobs": YC_BOARD,
             "/companies/happyrobot/jobs/zPohQWs-strategy-operations": yc_job("**About HappyRobot**\n\nOps role")}
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, text=pages[request.url.path]) if request.url.path in pages else httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    posts = ats.fetch_postings("yc", "happyrobot", client=client)
    known = {"90001"}  # déjà dans Mire : sa page n'est pas relue
    ats.complete_postings("yc", posts, known, client=client)
    assert posts[0].description.startswith("**About HappyRobot**\n\nOps role\n\nType: Full-time")
    assert "Minimum experience: 3+ years" in posts[0].description and "Skills: Python, Go" in posts[0].description
    assert posts[1].description is None and seen.count("/companies/happyrobot/jobs/abc-fde") == 0
    # Page d'offre en erreur : description laissée vide, sans exception
    ats.complete_postings("yc", posts, set(), client=client)
    assert posts[1].description is None
    # Autre ATS : rien à compléter, aucun appel
    before = len(seen)
    ats.complete_postings("ashby", [posting("1", "x", desc=None)], client=client)
    assert len(seen) == before


def test_detect_yc_last_and_never_guessed():
    yc_only = Company(name="HappyRobot", slug="happyrobot", website="https://happyrobot.ai",
                      careers_url="https://www.ycombinator.com/companies/happyrobot/jobs")
    board = ats.parse_postings("yc", YC_BOARD)
    fetch = boards({("yc", "happyrobot"): board})
    assert ats.detect_ats(yc_only, fetch, get_page=lambda url: "") == ("yc", "happyrobot")
    assert fetch.calls[-1] == ("yc", "happyrobot")  # essayé après les identifiants devinés
    assert not any(kind == "yc" for kind, _ in fetch.calls[:-1])  # jamais deviné
    # Un vrai ATS trouvé sur le site passe avant la page YC
    pages = {"https://happyrobot.ai": '<a href="https://jobs.ashbyhq.com/happyrobot">Careers</a>'}
    fetch = boards({("yc", "happyrobot"): board,
                    ("ashby", "happyrobot"): [posting("1", "Engineer", desc="Join HappyRobot")]})
    assert ats.detect_ats(yc_only, fetch, get_page=lambda url: pages.get(url, "")) == ("ashby", "happyrobot")
    # Sans lien YC, aucune requête vers YC
    other = Company(name="Inconnue", slug="inconnue", website="https://inconnue.io")
    fetch = boards({})
    ats.detect_ats(other, fetch, get_page=lambda url: "")
    assert fetch.calls and all(kind != "yc" for kind, _ in fetch.calls)


def test_collect_yc_adds_described_postings_and_defers_the_rest(db):
    company = Company(name="HappyRobot", slug="happyrobot", ats="yc", ats_slug="happyrobot")
    db.add(company)
    db.commit()
    fetch = boards({("yc", "happyrobot"): ats.parse_postings("yc", YC_BOARD)})
    asked = []

    def complete(ats_name, postings, known=frozenset()):
        for p in postings:
            if p.ats_job_id in known:
                continue
            asked.append(p.ats_job_id)
            if p.ats_job_id == "89409" and p.description is None:
                p.description = "HappyRobot ops role"  # l'autre page reste illisible

    run = collector.collect_all(db, fetch=fetch, detect=lambda c, f: None, complete=complete, concurrency=2)
    assert run.jobs_added == 1
    job = db.scalar(select(Job).where(Job.company_id == company.id))
    assert (job.title, job.summary, job.source, job.ats_job_id) == (
        "Strategy & Operations", "HappyRobot ops role", "ATS yc", "89409")
    # Passage suivant : l'offre connue n'est plus demandée, celle sans description est retentée
    asked.clear()
    collector.collect_all(db, fetch=fetch, detect=lambda c, f: None, complete=complete, concurrency=2)
    stats = collector.collect_company(db, company, fetch, complete=complete)
    assert "89409" not in asked and "90001" in asked and stats["deferred"] == 1


def test_vanished_board_triggers_new_detection(db):
    """Tableau d'offres disparu (404) : l'ATS est oublié et redétecté (ex. Mistral a quitté Lever)."""
    company = Company(name="Mistral AI", slug="mistral-ai", ats="lever", ats_slug="mistral")
    db.add(company)
    db.commit()

    def fetch(kind, slug):
        if (kind, slug) == ("ashby", "mistral"):
            return [posting("1", "Engineer", desc="Join Mistral AI")]
        raise ats.BoardNotFound("introuvable")

    first = collector.collect_company(db, company, fetch, detect=lambda c, f: ("ashby", "mistral"))
    assert "redétecter" in first["error"] and company.ats is None and company.ats_probed_at is None
    again = collector.collect_company(db, company, fetch, detect=lambda c, f: ("ashby", "mistral"))
    assert again["detected"] == "ashby/mistral" and len(again["added"]) == 1
    # Erreur passagère (pas un 404) : l'ATS est gardé
    company.ats, company.ats_slug = "lever", "mistral"

    def down(kind, slug):
        raise ats.ATSError("ATS injoignable")

    collector.collect_company(db, company, down)
    assert (company.ats, company.ats_slug) == ("lever", "mistral")


def test_detection_reads_usual_careers_pages():
    """Lien vers l'ATS seulement sur /careers (pas sur l'accueil ni dans une URL connue)."""
    serval = Company(name="Serval", slug="serval", website="https://serval.com")
    pages = {"https://serval.com/careers": '<a href="https://jobs.ashbyhq.com/serval-hq">Open roles</a>'}
    fetch = boards({("ashby", "serval-hq"): [posting("1", "Engineer", desc="Join Serval")]})
    assert ats.detect_ats(serval, fetch, get_page=lambda url: pages.get(url, "")) == ("ashby", "serval-hq")


# --- Personio, Workable, Gem ---------------------------------------------------------------------

PERSONIO_XML = """<?xml version="1.0" encoding="UTF-8"?><workzag-jobs><position><id>2908898</id>
<subcompany>Agile Robots SE</subcompany><office>Munich</office><additionalOffices><office>Berlin</office>
</additionalOffices><department>Software</department><name>Robotics Software Engineer</name><jobDescriptions>
<jobDescription><name>Your tasks</name><value><![CDATA[<ul><li>ROS 2 navigation</li></ul>]]></value></jobDescription>
</jobDescriptions><employmentType>permanent</employmentType><seniority>experienced</seniority>
<schedule>full-time</schedule><yearsOfExperience>3-5</yearsOfExperience><createdAt>2026-11-26T16:55:38+00:00</createdAt>
</position></workzag-jobs>"""


def test_personio_workable_gem_parsing():
    import httpx

    [p] = ats.parse_postings("personio", PERSONIO_XML, "agile-robots-se")
    assert (p.ats_job_id, p.title, p.location, p.department, str(p.published_on)) == (
        "2908898", "Robotics Software Engineer", "Munich | Berlin", "Software", "2026-11-26")
    assert p.url == "https://agile-robots-se.jobs.personio.de/job/2908898"
    assert "Your tasks" in p.description and "ROS 2" in p.description and "Years of experience: 3-5" in p.description
    [w] = ats.parse_postings("workable", {"name": "Hugging Face", "jobs": [{
        "title": "ML Engineer", "shortcode": "81B46579FE", "shortlink": "https://apply.workable.com/j/81B46579FE",
        "city": "Paris", "country": "France", "telecommuting": True, "department": "Open Source",
        "published_on": "2026-05-29", "description": "<p>Transformers</p>", "requirements": "<p>PyTorch</p>"}]})
    assert (w.ats_job_id, w.location, w.work_mode, w.department) == ("81B46579FE", "Paris, France", "remote", "Open Source")
    assert w.description == "Transformers\n\nPyTorch"
    [g] = ats.parse_postings("gem", [{
        "id": "am9i", "title": "Backend Engineer", "absolute_url": "https://jobs.gem.com/codesignal/am9i",
        "content_plain": "Go, Postgres", "location": {"name": "United States - Remote"}, "location_type": "remote",
        "departments": [{"name": "Engineering"}], "first_published_at": "2026-10-26T17:44:28.230Z"}])
    assert (g.ats_job_id, g.work_mode, g.department, g.description) == ("am9i", "remote", "Engineering", "Go, Postgres")
    # Lecture réelle simulée : le slug sert à construire les liens Personio
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=PERSONIO_XML)))
    assert ats.fetch_postings("personio", "agile-robots-se", client=client)[0].url.startswith("https://agile-robots-se.")
    # Détection depuis les liens des pages carrières
    assert ats.ats_links('<a href="https://agile-robots-se.jobs.personio.de/job/1">x</a>') == [("personio", "agile-robots-se")]
    assert ats.ats_links("https://apply.workable.com/huggingface/ https://apply.workable.com/j/81B4") == [
        ("workable", "huggingface")]
    assert ats.ats_links("https://jobs.gem.com/codesignal/am9i") == [("gem", "codesignal")]
