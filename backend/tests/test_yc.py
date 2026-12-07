"""Import des entreprises YC récentes (yc.py) : source simulée, aucun appel réseau."""

from datetime import date

from sqlalchemy import select

from app import yc
from app.models import Company, SearchRun


def item(name, **fields):
    return {"name": name, "website": f"https://{name.lower()}.com", "status": "Active", "isHiring": True,
            "nonprofit": False, "all_locations": "London, England, United Kingdom", "one_liner": f"{name} fait X",
            "industries": ["B2B", "Infrastructure"], "regions": ["United Kingdom", "Europe"], "team_size": 12,
            "url": f"https://www.ycombinator.com/companies/{name.lower()}", **fields}


def test_batches_cover_the_last_two_years():
    names = [label for _, label, _ in yc.batches(date(2026, 11, 30), 24)]
    # Promotion en cours comprise (Demo Day en mars) ; Summer 2024 (septembre 2024) : plus de 24 mois
    assert names[0] == "Winter 2027" and "Fall 2026" in names and names[-1] == "Fall 2024"
    assert "Summer 2024" not in names and len(names) == 10


def test_place_and_headcount():
    assert yc.place("London, England, United Kingdom") == ("London", "GB")
    assert yc.place("San Francisco, CA, USA; Paris, France") == ("San Francisco", "US")
    assert yc.place("Paris, France") == ("Paris", "FR")
    assert yc.place("Remote") == ("Remote", None) and yc.place(None) == (None, None)
    assert yc.headcount(12) == "11-50" and yc.headcount(None) is None


def test_import_creates_completes_and_filters(db, monkeypatch):
    db.add(Company(name="Acme", slug="acme", website="https://acme.com"))  # déjà connue : complétée
    db.commit()
    batch = [item("Acme"), item("Bolt", all_locations="Paris, France"), item("Closed", status="Inactive"),
             item("Quiet", isHiring=False), item("Asia", regions=["Asia"], all_locations="Tokyo, Japan")]
    stats = yc.import_recent(db, fetch=lambda slug: batch if slug == "fall-2026" else [], today=date(2026, 11, 30))
    assert stats == {"batches": 1, "created": 2, "completed": 1, "skipped": 2}
    bolt = db.scalar(select(Company).where(Company.name == "Bolt"))
    assert (bolt.country, bolt.city, bolt.funding_stage, bolt.funding_announced_on) == (
        "FR", "Paris", "Seed", date(2026, 12, 15))
    assert bolt.investors == "Y Combinator (Fall 2026)" and bolt.careers_url.endswith("/bolt/jobs")
    acme = db.scalar(select(Company).where(Company.name == "Acme"))
    assert acme.country == "GB" and acme.description == "Acme fait X"
    run = db.scalar(select(SearchRun).where(SearchRun.kind == "yc"))
    assert run.status == "termine" and not yc.due(db)

    # Restreint aux régions voulues ; un second import ne crée aucun doublon
    monkeypatch.setenv("YC_REGIONS", "Europe")
    again = yc.import_recent(db, fetch=lambda slug: batch if slug == "fall-2026" else [], today=date(2026, 11, 30))
    assert again["created"] == 0 and db.scalar(select(Company).where(Company.name == "Asia")).country == "JP"


def test_due_is_weekly_and_can_be_disabled(db, monkeypatch):
    monkeypatch.setenv("YC_IMPORT", "true")
    assert yc.due(db)
    monkeypatch.setenv("YC_IMPORT", "false")
    assert not yc.due(db)
