"""Levées lues dans la presse (funding_news.py) : flux et Gemini simulés, aucun appel réseau."""

from datetime import date

from sqlalchemy import select

from app import funding_news as fn
from app.models import Company, SearchRun, Source


def rss(items: list[tuple[str, str, str]]) -> str:
    body = "".join(f"<item><title><![CDATA[{t}]]></title><link>{link}</link>"
                   f"<pubDate>{d}</pubDate><description><![CDATA[<p>{t} : détails</p>]]></description></item>"
                   for t, link, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'


PAGE1 = rss([
    ("ElevenLabs raises $500M Series D at $11B valuation", "https://tc.example/elevenlabs", "Tue, 01 Dec 2026 08:00:00 +0000"),
    ("Index Ventures closes new $2B fund", "https://tc.example/index-fund", "Tue, 01 Dec 2026 07:00:00 +0000"),
    ("Why AI coding tools are everywhere", "https://tc.example/opinion", "Mon, 30 Nov 2026 10:00:00 +0000"),
    ("Acme lève 12 millions d'euros en Série A", "https://tc.example/acme", "Mon, 30 Nov 2026 09:00:00 +0000"),
])


class FakeLLM:
    def __init__(self):
        self.calls = []

    def extract_fundings(self, instruction, contents, model_cls):
        self.calls.append(contents)
        out = []
        if "ElevenLabs" in contents:
            out.append({"article": 0, "company": "ElevenLabs", "website": "https://www.elevenlabs.io/careers",
                        "round": "Series D", "amount_millions": 500, "currency": "USD", "investors": "a16z, ICONIQ",
                        "city": "London", "country": "gb", "sector": "AI voice", "description": "Voix de synthèse"})
        if "Acme" in contents:
            n = contents.count("<article") - 1  # Acme est le dernier article du lot
            out.append({"article": n, "company": "Acme", "round": "Série A", "amount_millions": 12, "currency": "EUR"})
        if "Index Ventures" in contents:  # un modèle peut se tromper : sans tour ni montant, ignoré
            out.append({"article": 1, "company": "Index Ventures"})
        return model_cls.model_validate({"fundings": out}), {}


def only_feed(db, url="https://tc.example/feed/"):
    fn.feeds(db)  # flux par défaut ajoutés, puis désactivés (une source se désactive, elle ne se supprime pas)
    db.query(Source).update({Source.active: False})
    db.add(Source(name="TC (RSS)", kind="funding_radar", query=url))
    db.commit()


def test_parse_filter_and_fields():
    items = fn.parse_feed(PAGE1, "TC")
    assert [a.title for a in items][0] == "ElevenLabs raises $500M Series D at $11B valuation"
    assert items[0].published == date(2026, 12, 1) and "détails" in items[0].summary
    assert [fn.is_funding(a) for a in items] == [True, True, False, True]  # le fonds sera écarté par Gemini
    assert fn.parse_feed("<html>pas un flux", "TC") == []
    assert fn.round_label("Series D") == "Série D" and fn.round_label("Seed") == "Seed"
    assert fn.round_label("Series B+") == "Série B" and fn.round_label("bridge") is None
    assert fn.website_of("https://www.elevenlabs.io/careers") == "https://elevenlabs.io"
    assert fn.website_of("n/a") is None


def test_import_creates_updates_and_remembers_links(db, monkeypatch):
    only_feed(db)
    db.add(Company(name="Acme", slug="acme", funding_stage="Seed", funding_announced_on=date(2025, 1, 10),
                   investors="Kima"))
    db.commit()
    llm = FakeLLM()
    pages = []

    def fetch(url, page=1):
        pages.append(page)
        return PAGE1 if page == 1 else ""

    stats = fn.import_news(db, llm, fetch=fetch)
    assert pages == [1, 2]  # premier passage : archives tant qu'il y en a
    assert (stats["articles"], stats["candidates"], stats["created"], stats["updated"], stats["skipped"]) == (4, 3, 1, 1, 1)
    eleven = db.scalar(select(Company).where(Company.name == "ElevenLabs"))
    assert (eleven.website, eleven.country, eleven.funding_stage, eleven.funding_announced_on) == (
        "https://elevenlabs.io", "GB", "Série D", date(2026, 12, 1))
    assert float(eleven.funding_amount_meur) == 460.0 and eleven.investors == "a16z, ICONIQ"
    acme = db.scalar(select(Company).where(Company.name == "Acme"))
    assert (acme.funding_stage, float(acme.funding_amount_meur), acme.funding_announced_on, acme.investors) == (
        "Série A", 12.0, date(2026, 11, 30), "Kima")  # levée plus récente : remplace l'ancienne
    assert db.scalar(select(Company).where(Company.name == "Index Ventures")) is None
    monkeypatch.setenv("FUNDING_NEWS", "true")
    assert not fn.due(db)  # passage du jour fait

    # Passage suivant : articles déjà lus ignorés, aucun appel Gemini
    llm.calls.clear()
    again = fn.import_news(db, llm, fetch=fetch)
    assert again["articles"] == 0 and llm.calls == []
    run = db.scalars(select(SearchRun).where(SearchRun.kind == "levees").order_by(SearchRun.id.desc())).first()
    assert run.status == "termine" and "https://tc.example/elevenlabs" in run.details["links"]


def test_default_feeds_and_gemini_failure_keeps_articles_for_later(db):
    feeds = fn.feeds(db)
    assert ("TechCrunch Venture (RSS)", "https://techcrunch.com/category/venture/feed/") in feeds

    only_feed(db)

    class Broken:
        def extract_fundings(self, *a):
            raise RuntimeError("quota")

    try:
        fn.import_news(db, Broken(), fetch=lambda url, page=1: PAGE1 if page == 1 else "")
    except RuntimeError:
        pass
    run = db.scalar(select(SearchRun).where(SearchRun.kind == "levees"))
    assert run.status == "echec" and run.details["links"] == []
    assert fn.seen_links(db) is None  # rien n'est marqué comme lu : repris au prochain passage


def test_legal_suffixes_and_media_sites(db):
    from app.agent_api import CompanyIndex
    from app.dedup import company_name

    assert company_name("Payhawk Ltd.") == "Payhawk" and company_name("MegaRobo Co. Ltd.") == "MegaRobo"
    assert company_name("Genesis AI SAS") == "Genesis AI" and company_name("Science Corp.") == "Science"
    assert company_name("The Browser Company") == "The Browser Company"
    db.add(Company(name="Genesis AI", slug="genesis-ai"))
    db.commit()
    assert CompanyIndex(db).find("Genesis AI SAS", None).name == "Genesis AI"
    assert fn.website_of("https://frenchweb.fr", "https://www.frenchweb.fr/quandela/1") is None
    assert fn.website_of("https://www.quandela.com", "https://www.frenchweb.fr/quandela/1") == "https://quandela.com"
    assert fn.website_of("linkedin.com/company/x", "") is None


def test_backfill_stops_at_24_months(db):
    only_feed(db)
    old = rss([("Oldco raises $10M Series A", "https://tc.example/old", "Mon, 01 Jun 2020 08:00:00 +0000")])
    pages = []

    def fetch(url, page=1):
        pages.append(page)
        return PAGE1 if page == 1 else old

    stats = fn.import_news(db, FakeLLM(), fetch=fetch, pages=10)
    assert pages == [1, 2] and stats["articles"] == 4  # page 2 : plus de 24 mois, ni lue ni suivie


def test_explicit_backfill_continues_past_known_articles(db):
    only_feed(db)
    older = rss([("Etched raises $120M Series A", "https://tc.example/etched", "Mon, 01 Jun 2026 08:00:00 +0000")])
    fn.import_news(db, FakeLLM(), fetch=lambda url, page=1: PAGE1 if page == 1 else "")
    pages = []

    def fetch(url, page=1):
        pages.append(page)
        return {1: PAGE1, 2: older}.get(page, "")

    stats = fn.import_news(db, FakeLLM(), fetch=fetch, pages=5)
    assert pages == [1, 2, 3] and stats["articles"] == 1  # page 1 déjà lue, page 2 lue quand même


def test_gemini_overloaded_retries_then_skips_only_that_batch(db, monkeypatch):
    """Gemini surchargé : le lot est retenté ; s'il échoue encore, les autres lots sont enregistrés et ses
    articles restent à lire (repris au passage suivant) au lieu d'arrêter tout le rattrapage."""
    from app.llm import LLMError

    only_feed(db)
    monkeypatch.setattr(fn, "BATCH", 1)  # un article par lot
    waits = []

    class Overloaded(FakeLLM):
        def extract_fundings(self, instruction, contents, model_cls):
            if "Acme" in contents:
                raise LLMError("Gemini est surchargé")
            return super().extract_fundings(instruction, contents, model_cls)

    stats = fn.import_news(db, Overloaded(), fetch=lambda url, page=1: PAGE1 if page == 1 else "", sleep=waits.append)
    assert waits == list(fn.RETRY_DELAYS_S)  # le lot d'Acme : deux nouvelles tentatives, puis abandonné
    assert stats["created"] == 1 and db.scalar(select(Company).where(Company.name == "ElevenLabs")) is not None
    run = db.scalar(select(SearchRun).where(SearchRun.kind == "levees"))
    assert run.status == "termine" and "1 articles non analysés" in run.details["errors"][0]
    links = fn.seen_links(db)
    assert "https://tc.example/elevenlabs" in links and "https://tc.example/acme" not in links
