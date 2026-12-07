"""Job boards Getro des fonds (vc_boards.py) : boards simulés, aucun appel réseau."""

import json
from datetime import UTC, date, datetime, timedelta

import httpx
from sqlalchemy import select

from app import collector, vc_boards
from app.models import Company, SearchRun, Source


def page(props: dict) -> str:
    data = json.dumps({"props": {"pageProps": props}})
    return f'<html><script id="__NEXT_DATA__" type="application/json">{data}</script></html>'


def company(name, slug, **kw):
    return {"name": name, "slug": slug, "domain": f"{slug}.ai", "websiteUrl": f"http://{slug}.ai",
            "orgType": "private", "hasActiveJobs": True, "activeJobsCount": 12, "stage": "series_b",
            "founded": "2022", "approxEmployees": 80, "industryTags": ["Artificial Intelligence (AI)", "Software"],
            "locations": [{"name": "San Francisco, CA, USA"}], "description": f"{name} builds agents", **kw}


def sitemap(urls: list[str], index: bool = False) -> str:
    tag, item = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    body = "".join(f"<{item}><loc>{u}</loc></{item}>" for u in urls)
    return f'<?xml version="1.0"?><{tag} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</{tag}>'


def getro(base: str, companies: list[dict], jobs: dict[str, str], robots: str = "User-agent: *\nAllow: /"):
    """Faux board : {chemin: contenu} ; `jobs` : slug -> lien de candidature de sa première offre."""
    pages = {
        "/robots.txt": robots,
        "/sitemap.xml": sitemap([f"{base}/sitemap_main.xml", f"{base}/sitemap_companies.xml",
                                 f"{base}/sitemap_jobs1.xml"], index=True),
        "/sitemap_companies.xml": sitemap([f"{base}/companies/{c['slug']}" for c in companies]),
        "/sitemap_jobs1.xml": sitemap([f"{base}/companies/{s}/jobs/1-engineer" for s in jobs]),
    }
    for c in companies:
        pages[f"/companies/{c['slug']}"] = page({"company": c})
    for slug, link in jobs.items():
        pages[f"/companies/{slug}/jobs/1-engineer"] = page({"initialState": {"jobs": {"currentJob": {
            "applicationMethod": "external", "applicationPath": link}}}})
    return pages


def transport(boards: dict[str, dict[str, str]], seen: list[str]):
    def handler(request: httpx.Request):
        seen.append(f"{request.url.host}{request.url.path}")
        body = boards.get(f"https://{request.url.host}", {}).get(request.url.path)
        return httpx.Response(200, text=body) if body is not None else httpx.Response(404)

    return httpx.MockTransport(handler)


def reader_for(boards_pages, seen):
    client = httpx.Client(transport=transport(boards_pages, seen))

    def read(board, known, wanted):
        return vc_boards.read_board(board, known, wanted, client=client, delay=0)

    return read


ACCEL = "https://jobs.accel.com"
MENLO = "https://jobs.menlovc.com"


def test_filters_and_fields():
    today = date(2026, 12, 1)
    assert vc_boards.wanted(company("Decagon", "decagon-2"), today)
    assert not vc_boards.wanted(company("Old", "old", founded="2007"), today)  # vieille participation
    assert not vc_boards.wanted(company("Gone", "gone", stage="acquisition"), today)
    assert not vc_boards.wanted(company("Listed", "listed", orgType="public"), today)
    assert not vc_boards.wanted(company("Quiet", "quiet", hasActiveJobs=False), today)
    assert vc_boards.wanted(company("NoDate", "nodate", founded=None), today)
    assert vc_boards.stage_label("series_d") == "Série D" and vc_boards.stage_label("seed") == "Seed"
    assert vc_boards.stage_label("other") is None
    assert vc_boards.place([{"name": "Dubai - United Arab Emirates"}]) == ("Dubai", "AE")
    assert vc_boards.place([{"name": "Stockholm, Sweden"}]) == ("Stockholm", "SE")
    data = vc_boards.fields(company("Decagon", "decagon-2"), "Accel", "https://jobs.ashbyhq.com/decagon/1")
    assert (data["website"], data["country"], data["funding_stage"], data["investors"], data["headcount"]) == (
        "https://decagon-2.ai", "US", "Série B", "Accel", "51-200")
    assert data["careers_url"] == "https://jobs.ashbyhq.com/decagon/1"


def test_import_creates_completes_and_reads_ats_link(db, monkeypatch):
    db.add(Company(name="Lovable", slug="lovable", website="https://lovable.dev"))  # déjà connue
    db.commit()
    accel = getro(ACCEL, [company("Decagon", "decagon-2"), company("Lovable", "lovable-2", websiteUrl="https://lovable.dev"),
                          company("Packlink", "packlink", stage="acquisition")],
                  {"decagon-2": "https://jobs.ashbyhq.com/decagon/123", "lovable-2": "mailto:jobs@lovable.dev",
                   "packlink": "https://jobs.lever.co/packlink/1"})
    menlo = getro(MENLO, [company("Lovable", "lovable-2", websiteUrl="https://lovable.dev")], {})
    seen: list[str] = []
    vc_boards.boards(db)  # boards par défaut ajoutés, puis désactivés
    db.query(Source).update({Source.active: False})
    db.add_all([Source(name="Accel", kind="vc_board", query=f"{ACCEL}/jobs"),
                Source(name="Menlo Ventures", kind="vc_board", query=MENLO)])
    db.commit()
    stats = vc_boards.import_boards(db, read=reader_for({ACCEL: accel, MENLO: menlo}, seen))
    assert stats["created"] == 1 and stats["completed"] == 2 and stats["kept"] == 3  # Lovable : par chaque board
    decagon = db.scalar(select(Company).where(Company.name == "Decagon"))
    assert (decagon.funding_stage, decagon.investors, decagon.country, decagon.careers_url) == (
        "Série B", "Accel", "US", "https://jobs.ashbyhq.com/decagon/123")
    lovable = db.scalar(select(Company).where(Company.name == "Lovable"))
    assert lovable.investors == "Accel, Menlo Ventures" and lovable.careers_url is None  # pas un lien d'ATS
    assert db.scalar(select(Company).where(Company.name == "Packlink")) is None
    assert "jobs.accel.com/companies/packlink/jobs/1-engineer" not in seen  # pas de page d'offre pour une écartée
    # Boards par défaut ajoutés aux sources
    assert db.scalar(select(Source).where(Source.name == "General Catalyst (job board)")).kind == "vc_board"
    run = db.scalar(select(SearchRun).where(SearchRun.kind == "vc_boards"))
    monkeypatch.setenv("VC_BOARDS_IMPORT", "true")
    assert run.status == "termine" and run.details["full"] and not vc_boards.due(db)  # passage de la semaine fait

    # Collecte : l'ATS est détecté depuis le lien lu sur le board
    found = collector.ats.detect_ats(decagon, fetch=lambda kind, slug: (_ for _ in ()).throw(collector.ats.ATSError())
                                     if (kind, slug) != ("ashby", "decagon")
                                     else [collector.ats.Posting("1", "Engineer", description="Join Decagon")],
                                     get_page=lambda url: "")
    assert found == ("ashby", "decagon")


def test_next_run_reads_only_new_companies(db):
    vc_boards.boards(db)  # boards par défaut ajoutés, puis désactivés
    db.query(Source).update({Source.active: False})
    db.add(Source(name="Accel", kind="vc_board", query=ACCEL))
    db.commit()
    first = getro(ACCEL, [company("Decagon", "decagon-2")], {})
    vc_boards.import_boards(db, read=reader_for({ACCEL: first}, []))
    later = datetime.now(UTC) + timedelta(days=7)
    second = getro(ACCEL, [company("Decagon", "decagon-2"), company("Serval", "serval-2")], {})
    seen: list[str] = []
    stats = vc_boards.import_boards(db, read=reader_for({ACCEL: second}, seen), now=later)
    assert stats["created"] == 1 and "jobs.accel.com/companies/decagon-2" not in seen
    assert "jobs.accel.com/companies/serval-2" in seen
    # Un mois après la dernière relecture complète : tout est relu
    seen.clear()
    vc_boards.import_boards(db, read=reader_for({ACCEL: second}, seen), now=later + timedelta(days=31))
    assert "jobs.accel.com/companies/decagon-2" in seen


def test_robots_budget_and_broken_board(db):
    pages = getro(ACCEL, [company("Decagon", "decagon-2"), company("Serval", "serval-2")], {},
                  robots="User-agent: *\nDisallow: /companies/serval-2")
    seen: list[str] = []
    client = httpx.Client(transport=transport({ACCEL: pages}, seen))
    board = vc_boards.Board("Accel (job board)", ACCEL)
    res = vc_boards.read_board(board, None, vc_boards.wanted, client=client, delay=0)
    assert [c["name"] for c in res.companies] == ["Decagon"] and "jobs.accel.com/companies/serval-2" not in seen
    # Budget épuisé : rien n'est lu, tout reste pour le passage suivant (et n'est pas marqué comme lu)
    res = vc_boards.read_board(board, None, vc_boards.wanted, client=client, delay=0, budget_s=0)
    assert res.companies == [] and res.remaining == 2 and res.slugs == []
    # Board illisible : erreur consignée, sans exception
    res = vc_boards.read_board(vc_boards.Board("X (job board)", "https://jobs.x.com"), None, vc_boards.wanted,
                               client=client, delay=0)
    assert res.error and res.companies == []


def test_coverage_report(db):
    from app import coverage
    from app.models import Job

    serval = Company(name="Serval", slug="serval", ats="ashby", ats_slug="serval", investors="General Catalyst")
    db.add_all([serval, Company(name="Mistral AI", slug="mistral-ai")])
    db.flush()
    db.add(Job(company_id=serval.id, title="Engineer"))
    db.commit()
    result = coverage.report(db, ["Serval", "Mistral AI", "Harvey"])
    assert (result["found"], result["readable"], result["with_jobs"], result["total"]) == (2, 1, 1, 3)
    text = coverage.render(result)
    assert "Harvey" in text and "non trouvée" in text and "Trouvées : 2/3" in text


def test_other_stage_kept_and_refused_pages_retried(db):
    today = date(2026, 12, 1)
    assert vc_boards.wanted(company("Decagon", "decagon-2", stage="other"), today)  # stade inconnu de Getro
    assert vc_boards.wanted(company("Rogo", "rogo-2", stage="series_unknown"), today)
    assert vc_boards.wanted(company("PI", "pi", stage=None), today)
    assert not vc_boards.wanted(company("Old", "old", stage="other", founded="2004"), today)

    names = [f"boite{i}" for i in range(8)]
    pages = getro(ACCEL, [company(n.capitalize(), n) for n in names], {})
    calls = {"n": 0}

    def handler(request: httpx.Request):
        if request.url.path.startswith("/companies/"):
            calls["n"] += 1
            if calls["n"] > 1:  # le board refuse après la première page
                return httpx.Response(403, text="Forbidden")
        body = pages.get(request.url.path)
        return httpx.Response(200, text=body) if body is not None else httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = vc_boards.read_board(vc_boards.Board("Accel (job board)", ACCEL), None, vc_boards.wanted,
                               client=client, delay=0)
    assert res.slugs == ["boite0"] and res.remaining == 7 and "refusé" in res.error
    assert calls["n"] == 1 + vc_boards.REFUSALS_STOP  # arrêt après REFUSALS_STOP refus d'affilée


def test_ats_link_read_from_scraped_job_url():
    """Offre récupérée sur la page carrières : le lien vers l'ATS est dans `url` (applicationPath vide)."""
    scraped = page({"initialState": {"jobs": {"currentJob": {
        "applicationMethod": "method_not_defined", "applicationPath": None, "source": "career_page",
        "url": "https://jobs.ashbyhq.com/legora/6a3f389b-0483-4434-a776-4c0f"}}}})
    assert vc_boards.application_link(scraped) == "https://jobs.ashbyhq.com/legora/6a3f389b-0483-4434-a776-4c0f"
    linkedin = page({"initialState": {"jobs": {"currentJob": {"url": "https://www.linkedin.com/jobs/view/1"}}}})
    assert vc_boards.application_link(linkedin) is None
