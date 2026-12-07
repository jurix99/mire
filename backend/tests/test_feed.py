"""Offres proposées (GET /api/jobs/feed) : recherche des plus proches puis reclassement du seul lot, filtres en SQL."""

from datetime import UTC, date, datetime, timedelta

from app import services
from app.models import Company, Job, JobFeedback


def add_jobs(db, n: int, **fields) -> list[Job]:
    acme = db.query(Company).filter_by(slug="acme").first() or Company(name="Acme", slug="acme")
    jobs = [Job(company=acme, title=f"Poste {i}", published_on=date.today() - timedelta(days=i), **fields)
            for i in range(n)]
    db.add_all(jobs)
    db.commit()
    return jobs


def test_feed_sends_the_best_few_not_all(db, as_user, alice):
    add_jobs(db, 30, role_family="data_engineering")
    client = as_user(alice)
    out = client.get("/api/jobs/feed", params={"limit": 10}).json()
    assert out["total"] == 30 and out["limit"] == 10
    assert len(out["jobs"]) == 10 and all(j["summary"] is None for j in out["jobs"])  # liste : sans description


def test_feed_retrieves_target_family_beyond_nearest(db, as_user, alice):
    """Recherche hybride : une offre du métier visé, ancienne et sans embedding, est retrouvée et passe devant
    les offres récentes d'un autre métier (le métier visé pèse le plus au classement)."""
    add_jobs(db, 40, role_family="vente")
    [backend] = add_jobs(db, 1, role_family="backend")
    backend.published_on = date.today() - timedelta(days=90)
    db.commit()
    client = as_user(alice)
    client.patch("/api/profile", json={"preferences": {"roles": ["Backend"]}})
    out = client.get("/api/jobs/feed", params={"limit": 5}).json()
    ids = [j["id"] for j in out["jobs"] if not j["hidden_reason"]]
    assert len(ids) == 5 and ids[0] == backend.id


def test_feed_filters_in_sql_and_keeps_own_reactions(db, as_user, alice):
    jobs = add_jobs(db, 12, role_family="backend", location="Paris", work_mode="remote")
    other = add_jobs(db, 3, role_family="vente", location="Lyon")
    liked = other[0]
    liked.closed_at = datetime.now(UTC)  # offre aimée puis fermée : toujours dans « J'aime »
    db.add(JobFeedback(user_id=alice.id, job_id=liked.id, sentiment="like", reasons=[]))
    db.commit()
    client = as_user(alice)

    out = client.get("/api/jobs/feed", params={"metier": "backend", "lieu": "Paris", "mode": "remote"}).json()
    assert out["total"] == 12 and {j["role_family"] for j in out["jobs"]} == {"backend"}

    found = client.get("/api/jobs/feed", params={"q": "poste 3"}).json()
    assert {j["title"] for j in found["jobs"]} == {"Poste 3"} and found["total"] == 1

    everything = client.get("/api/jobs/feed").json()
    assert liked.id in {j["id"] for j in everything["jobs"]}  # retour de l'utilisateur, même hors du lot
    assert everything["total"] == len(jobs) + 2  # offres ouvertes seulement


def test_feed_by_date_and_more(db, as_user, alice):
    jobs = add_jobs(db, 20)
    client = as_user(alice)
    out = client.get("/api/jobs/feed", params={"tri": "date", "limit": 5}).json()
    assert [j["id"] for j in out["jobs"]] == [j.id for j in jobs[:5]]  # les plus récentes
    more = client.get("/api/jobs/feed", params={"tri": "date", "limit": 15}).json()
    assert len(more["jobs"]) == 15
    assert services.FEED_MAX >= client.get("/api/jobs/feed", params={"limit": 10_000}).json()["limit"]
