"""Couverture de la découverte : Mire trouve-t-il SEUL les entreprises qui ont levé et recrutent ?

Jeu de contrôle : des entreprises dont on sait qu'elles ont levé et recrutent (liste « AI unicorns hiring »,
décembre 2026). Elles ne sont jamais ajoutées à la main : on mesure si les sources automatiques (boards des fonds,
presse, YC, agent) les ont trouvées, si leur ATS est lisible et combien d'offres ouvertes Mire a collectées.

`python -m app.jobs couverture` : tableau et taux de couverture, à suivre d'un passage à l'autre.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ats
from .dedup import company_key
from .models import Company, Job

REFERENCE = [
    "Serval", "Rogo", "HappyRobot", "Baseten", "Physical Intelligence", "Wonderful", "Sierra", "ElevenLabs",
    "Profound", "Sarvam AI", "Harvey", "Decagon", "LangChain", "Mistral AI", "NEURA Robotics", "Hadrian", "Replit",
    "Lila Sciences", "Cognition", "Cohere", "Agile Robots", "Avride", "Etched", "EliseAI", "Lovable",
    "Applied Intuition", "Snorkel AI", "OpenAI", "Waymo", "Vercel", "Scale AI", "Parloa",
]


def report(db: Session, names: list[str] = REFERENCE) -> dict:
    by_key: dict[str, Company] = {}
    for c in db.scalars(select(Company)):
        by_key.setdefault(company_key(c.name), c)
    rows = []
    for name in names:
        c = by_key.get(company_key(name))
        if c is None:
            rows.append({"name": name, "found": False})
            continue
        open_jobs = db.scalar(select(func.count(Job.id)).where(Job.company_id == c.id, Job.closed_at.is_(None))) or 0
        rows.append({"name": name, "found": True, "investors": c.investors, "stage": c.funding_stage,
                     "announced_on": c.funding_announced_on, "readable": c.ats in ats.SUPPORTED and bool(c.ats_slug),
                     "ats": f"{c.ats}/{c.ats_slug}" if c.ats else None, "open_jobs": open_jobs})
    found = [r for r in rows if r["found"]]
    return {"rows": rows, "found": len(found), "readable": sum(r["readable"] for r in found),
            "with_jobs": sum(r["open_jobs"] > 0 for r in found), "total": len(rows)}


def render(result: dict) -> str:
    lines = []
    for r in result["rows"]:
        if not r["found"]:
            lines.append(f"  -  {r['name']:<22} non trouvée")
            continue
        lines.append(f"  ok {r['name']:<22} ATS {r['ats'] or '?':<28} {r['open_jobs']:>4} offres  "
                     f"{r['stage'] or ''} {r['announced_on'] or ''}  ({(r['investors'] or '')[:40]})")
    t = result["total"]
    lines.append(f"Trouvées : {result['found']}/{t} ; ATS lisible : {result['readable']}/{t} ; "
                 f"avec des offres : {result['with_jobs']}/{t}")
    return "\n".join(lines)
