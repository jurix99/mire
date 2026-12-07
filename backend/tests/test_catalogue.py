"""Catalogue d'une base vers une autre (catalogue.py) : fusion sans écrasement, sans les comptes."""

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete, select

from app import catalogue, taxonomy
from app.models import EMBEDDING_DIM, Company, Job, JobFeedback, JobSkill, SearchRun, Source, User


def vec(i):
    return [1.0 if k == i else 0.0 for k in range(EMBEDDING_DIM)]


def local_catalogue(db):
    taxonomy.sync(db)
    src = Source(name="Board Sequoia", kind="vc_board", query="https://jobs.sequoiacap.com", added_by="user")
    acme = Company(name="Acme", slug="acme", website="https://acme.ai", ats="ashby", ats_slug="acme",
                   funding_stage="Série B", funding_amount_meur=Decimal("40.0"), funding_announced_on=date(2026, 10, 1))
    newco = Company(name="NewCo", slug="newco", website="https://newco.ai", country="FR")
    db.add_all([src, acme, newco])
    db.flush()
    now = datetime(2026, 12, 1, tzinfo=UTC)
    known = Job(company=acme, title="Backend Engineer", url="https://jobs.ashbyhq.com/acme/1", summary="Python",
                source_id=src.id, salary="70-90 k€")
    fresh = Job(company=newco, title="ML Engineer", url="https://newco.ai/jobs/2", summary="PyTorch",
                published_on=date(2026, 11, 30))
    db.add_all([known, fresh])
    db.flush()
    for job, i in ((known, 0), (fresh, 1)):
        job.embedding, job.embedded_at = vec(i), now
        job.role_family, job.seniority_level, job.classified_at, job.taxonomy_version = "backend", "senior", now, 1
    db.add(JobSkill(job_id=fresh.id, skill_id="python"))
    db.add(SearchRun(kind="levees", status="termine", details={"links": ["https://presse/a"]}))
    db.add(SearchRun(kind="vc_boards", status="termine", details={"full": True, "slugs": {"b": ["acme"]}}))
    db.commit()


def test_export_then_merge_into_a_base_with_its_own_accounts(db, tmp_path):
    local_catalogue(db)
    path = tmp_path / "catalogue.jsonl.gz"
    counts = catalogue.export(db, path)
    assert counts == {"source": 1, "company": 2, "job": 2, "run": 2}

    # « Production » : ses comptes et son propre catalogue, plus pauvre ; l'offre connue n'a ni embedding ni classement
    db.execute(delete(JobSkill))
    db.execute(delete(Job))
    db.execute(delete(Company))
    db.execute(delete(Source))
    db.execute(delete(SearchRun))
    db.commit()
    bob = User(linkedin_sub="prod-bob", name="Bob")
    acme = Company(name="ACME Inc.", slug="acme-inc", funding_stage="Série C", funding_announced_on=date(2026, 11, 15))
    db.add_all([bob, acme])
    db.flush()
    known = Job(company=acme, title="Backend Engineer", url="https://jobs.ashbyhq.com/acme/1?utm_source=x",
                summary="Python")
    db.add(known)
    db.flush()
    db.add(JobFeedback(user_id=bob.id, job_id=known.id, sentiment="like", reasons=[]))
    db.add(SearchRun(kind="levees", status="termine", details={"links": ["https://presse/prod"]}))
    db.commit()

    trial = catalogue.import_file(db, path, dry_run=True)
    assert trial["jobs_created"] == 1 and db.scalar(select(Company).where(Company.slug == "newco")) is None

    stats = catalogue.import_file(db, path)
    assert stats["companies_created"] == 1 and stats["jobs_created"] == 1 and stats["sources_created"] == 1
    db.expire_all()

    acme = db.scalar(select(Company).where(Company.slug == "acme-inc"))  # retrouvée par nom, pas dupliquée
    assert acme.ats == "ashby" and acme.website == "https://acme.ai"  # champs vides complétés
    assert acme.funding_stage == "Série C"  # levée de la base plus récente : gardée
    known = db.scalar(select(Job).where(Job.company_id == acme.id))
    assert known.salary == "70-90 k€" and known.role_family == "backend" and known.embedded_at is not None
    assert db.scalar(select(JobFeedback.user_id)) == bob.id  # comptes et retours intacts
    assert db.scalar(select(User.id).where(User.linkedin_sub == "prod-bob")) == bob.id

    fresh = db.scalar(select(Job).where(Job.title == "ML Engineer"))
    assert fresh.company.name == "NewCo" and fresh.published_on == date(2026, 11, 30)
    assert fresh.classified_at is not None and fresh.embedded_at is not None  # rien à recalculer
    assert [float(x) for x in fresh.embedding][1] == 1.0
    assert db.scalars(select(JobSkill.skill_id).where(JobSkill.job_id == fresh.id)).all() == ["python"]

    links = db.scalar(select(SearchRun.details).where(SearchRun.kind == "levees").order_by(SearchRun.id.desc()))
    assert set(links["links"]) == {"https://presse/a", "https://presse/prod"}  # liens déjà lus des deux bases

    again = catalogue.import_file(db, path)  # relancer ne duplique rien
    assert again["companies_created"] == 0 and again["jobs_created"] == 0
    assert db.query(Job).count() == 2 and db.query(Company).count() == 2


def test_import_from_a_signed_link(db, tmp_path, monkeypatch):
    """Job ponctuel en production : le fichier vient d'un lien (CATALOGUE_URL), jamais écrit dans les journaux."""
    import httpx

    from app import jobs

    local_catalogue(db)
    path = tmp_path / "catalogue.jsonl.gz"
    catalogue.export(db, path)
    body = path.read_bytes()
    db.execute(delete(JobSkill))
    db.execute(delete(Job))
    db.execute(delete(Company))
    db.commit()

    def fake_stream(method, url, **kw):
        assert url == "https://stockage/catalogue?sig=secret"
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))).stream(
            method, url)

    monkeypatch.setattr(httpx, "stream", fake_stream)
    monkeypatch.setenv("CATALOGUE_URL", "https://stockage/catalogue?sig=secret")
    monkeypatch.setattr(catalogue.log, "info", lambda *a, **k: None)
    assert jobs.main(["import-catalogue"]) == 0
    assert db.query(Job).count() == 2 and db.query(Company).count() == 2
