"""Lance l'agent de recherche de Mire (Claude Code non interactif), avec un plafond de dépense.

Sert au job planifié côté serveur (Container Apps, image « agent » du Dockerfile) ; marche aussi en local.
agent/run-agent.ps1 reste le lanceur Windows (démarrage de docker compose dans WSL, journal dans agent/logs).

  python agent/run_agent.py decouverte              # levées des 2 dernières semaines, par zone
  python agent/run_agent.py rattrapage              # 24 derniers mois : tranches (zone, mois) pas encore faites
  python agent/run_agent.py rattrapage --months 6 --zones france
  python agent/run_agent.py offres                  # offres hors ATS lisible (Welcome to the Jungle, Notion…)
  python agent/run_agent.py recherche               # entreprises inconnues, trouvées par leurs offres

Variables d'environnement :
  MIRE_URL, MIRE_AGENT_TOKEN   API de l'agent (client agent/mire_api.py)
  ANTHROPIC_API_KEY            clé de l'API Anthropic utilisée par Claude Code
  AGENT_MODEL                  modèle (défaut : celui de Claude Code)
  AGENT_MAX_BUDGET_USD         plafond PAR PASSAGE, en dollars (défaut 5), appliqué par Claude Code
                               (--max-budget-usd)
  AGENT_TOTAL_BUDGET_USD       plafond de l'exécution entière, rattrapage compris (défaut : 4 x par passage) ;
                               une tranche n'est lancée que s'il reste au moins 0,50 $
  AGENT_CLAUDE_BIN             commande claude (défaut « claude » ; tests : faux binaire)

Zones (--zones, défaut toutes) : france, europe (hors France), monde (hors Europe). Chaque tranche (zone,
période) est un passage créé par ce lanceur avec sa zone et sa période ; un passage terminé est mémorisé par
Mire (GET coverage) : le rattrapage ne refait jamais une tranche déjà parcourue, il reprend là où il s'est
arrêté (plafond de dépense atteint, passage interrompu), de la plus récente à la plus ancienne, en alternant
les zones.

Les outils de l'agent sont limités à la recherche web, la lecture de pages, l'écriture dans agent/tmp/ et le
client de l'API de Mire : aucune autre commande. Sortie : journal sur la sortie standard (journaux du job) ;
code de retour 0 si tous les passages ont réussi.
"""

import argparse
import calendar
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "agent"
API_CMD = "uv run --no-project python agent/mire_api.py"
MIN_SLICE_BUDGET = 0.5
KINDS = ("decouverte", "rattrapage", "offres", "recherche")
ZONES = ("france", "europe", "monde")
# Passages en une seule exécution : type -> (consignes, libellé)
SINGLE_PASS = {
    "offres": ("prompt-offres.md", "offres hors ATS"),
    "recherche": ("prompt-recherche.md", "recherche partant des offres"),
}

DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
          "novembre", "décembre"]


def log(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


def fr_date(d: date, weekday: bool = False) -> str:
    text = f"{d.day} {MONTHS[d.month - 1]} {d.year}"
    return f"{DAYS[d.weekday()]} {text}" if weekday else text


def months_back(d: date, n: int) -> date:
    """Même jour n mois plus tôt (borné à la fin du mois)."""
    year, month0 = divmod(d.year * 12 + d.month - 1 - n, 12)
    return date(year, month0 + 1, min(d.day, calendar.monthrange(year, month0 + 1)[1]))


def allowed_tools() -> str:
    tools = ["WebSearch", "WebFetch", "Agent", "Edit(agent/tmp/**)", f"Bash({API_CMD}:*)"]
    if os.name == "nt":  # sous Windows, Claude Code exécute les commandes via PowerShell (ou Bash)
        tools.append(f"PowerShell({API_CMD}:*)")
    return ",".join(tools)


def mire_api(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    """Appel de l'API de l'agent par le client agent/mire_api.py : (code de retour, JSON lu ou None)."""
    cmd = [sys.executable, str(AGENT / "mire_api.py"), method, path]
    if body is not None:
        cmd.append(json.dumps(body))
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
    try:
        return r.returncode, json.loads(r.stdout) if r.stdout.strip() else None
    except json.JSONDecodeError:
        return r.returncode or 1, r.stdout.strip()[:300] or r.stderr.strip()[:300]


def mire_reachable(attempts: int = 6, pause: float = 15) -> bool:
    """L'API peut être à zéro réplique (démarrage à froid) : quelques essais espacés."""
    for i in range(attempts):
        code, out = mire_api("GET", "context")
        if code == 0:
            return True
        if i + 1 < attempts:
            time.sleep(pause)
    log(f"Échec : Mire ne répond pas ({str(out)[:300]})")
    return False


def run_claude(prompt: str, label: str, budget: float, model: str | None) -> tuple[int, float]:
    """Un passage de l'agent. Retourne (code, coût en dollars)."""
    base = shlex.split(os.environ.get("AGENT_CLAUDE_BIN", "claude"))
    base[0] = shutil.which(base[0]) or base[0]  # Windows : claude.cmd (installation npm) trouvé via PATHEXT
    cmd = base + [
        "-p", prompt, "--allowedTools", allowed_tools(), "--no-session-persistence",
        "--output-format", "json", "--max-budget-usd", f"{budget:.2f}"]
    if model:
        cmd += ["--model", model]
    log(f"Début : {label} (plafond {budget:.2f} $)")
    started = time.monotonic()
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                       env={**os.environ, "MSYS_NO_PATHCONV": "1"})
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except (json.JSONDecodeError, IndexError):
        out = {}
    cost = float(out.get("total_cost_usd") or 0)
    if out.get("result"):
        print(out["result"], flush=True)
    elif r.stdout.strip():
        print(r.stdout.strip()[-4000:], flush=True)
    if r.stderr.strip():
        print(r.stderr.strip()[-4000:], file=sys.stderr, flush=True)
    code = r.returncode or (1 if out.get("is_error") else 0)
    log(f"Fin : {label} (code {code}, {out.get('subtype', '?')}, {out.get('num_turns', '?')} tours, "
        f"{cost:.2f} $, {round(time.monotonic() - started)} s)")
    return code, cost


ZONE_LABEL = {"france": "France", "europe": "Europe hors France", "monde": "reste du monde (hors Europe)"}


@dataclass(frozen=True)
class Slice:
    """Tranche de découverte : une zone, une période d'annonces de levée."""

    zone: str
    start: date
    end: date
    run_kind: str  # decouverte | approfondi

    @property
    def label(self) -> str:
        return f"{ZONE_LABEL[self.zone]}, du {fr_date(self.start)} au {fr_date(self.end)} ({self.run_kind})"


def month_bounds(today: date, back: int) -> tuple[date, date]:
    """Mois calendaire complet, `back` mois avant le mois en cours (1 = le mois dernier) : des bornes stables
    d'une exécution à l'autre, pour reconnaître une tranche déjà faite."""
    start = months_back(today.replace(day=1), back)
    return start, start.replace(day=calendar.monthrange(start.year, start.month)[1])


def is_covered(s: Slice, coverage: list[dict]) -> bool:
    for c in coverage:
        try:
            if c["zone"] == s.zone and date.fromisoformat(c["period_start"]) <= s.start \
                    and date.fromisoformat(c["period_end"]) >= s.end:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def slices(kind: str, months: int, today: date, zones: list[str], coverage: list[dict]) -> list[Slice]:
    """Tranches à lancer, dans l'ordre. Découverte : les deux dernières semaines, pour chaque zone. Rattrapage :
    mois complets, du plus récent au plus ancien, les zones en alternance, sans les tranches déjà parcourues."""
    if kind == "decouverte":
        return [Slice(z, today - timedelta(days=14), today, "decouverte") for z in zones]
    out = []
    for back in range(1, months + 1):
        start, end = month_bounds(today, back)
        out += [s for z in zones if not is_covered(s := Slice(z, start, end, "approfondi"), coverage)]
    return out


def slice_prompt(s: Slice, run_id: int, today: date) -> str:
    base = (AGENT / "prompt.md").read_text(encoding="utf-8")
    return (f"{base}\n\n## Cette exécution\nZone : **{s.zone}** ({ZONE_LABEL[s.zone]}).\n"
            f"Période à couvrir : du {fr_date(s.start)} au {fr_date(s.end)} (dates des annonces de levée).\n"
            f"Le passage est DÉJÀ créé : run_id = {run_id} (n'appelle pas `POST runs`). "
            f"Date du jour : {fr_date(today, weekday=True)}.")


def single_prompt(kind: str, today: date) -> tuple[str, str]:
    prompt_file, label = SINGLE_PASS[kind]
    base = (AGENT / prompt_file).read_text(encoding="utf-8")
    return f"{base}\n\n## Cette exécution\nDate du jour : {fr_date(today, weekday=True)}.", label


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("kind", choices=KINDS, nargs="?", default="decouverte")
    parser.add_argument("--months", type=int, default=24, help="rattrapage : nombre de mois (1 à 24)")
    parser.add_argument("--zones", default=",".join(ZONES), help="zones, séparées par des virgules : "
                        "france, europe, monde (défaut : toutes)")
    args = parser.parse_args(argv)
    if not 1 <= args.months <= 24:
        parser.error("--months doit être compris entre 1 et 24")
    zones = [z.strip() for z in args.zones.split(",") if z.strip()]
    if not zones or any(z not in ZONES for z in zones):
        parser.error(f"--zones : parmi {', '.join(ZONES)}")
    per_run = float(os.environ.get("AGENT_MAX_BUDGET_USD") or 5)
    total = float(os.environ.get("AGENT_TOTAL_BUDGET_USD") or per_run * 4)
    model = os.environ.get("AGENT_MODEL", "").strip() or None

    log(f"Mire : {os.environ.get('MIRE_URL', 'http://localhost:8080')} ; passage {args.kind} ; "
        f"plafonds {per_run:.2f} $ par passage, {total:.2f} $ au total")
    if not mire_reachable():
        return 1
    (AGENT / "tmp").mkdir(exist_ok=True)
    today = date.today()
    spent, worst = 0.0, 0
    if args.kind in SINGLE_PASS:
        prompt, label = single_prompt(args.kind, today)
        code, cost = run_claude(prompt, label, min(per_run, total), model)
        log(f"Terminé : {cost:.2f} $ dépensés")
        return code

    coverage: list[dict] = []
    if args.kind == "rattrapage":
        code, out = mire_api("GET", "coverage")
        if code != 0 or not isinstance(out, list):
            log(f"Échec : tranches déjà faites illisibles ({str(out)[:300]})")
            return 1
        coverage = out
    todo = slices(args.kind, args.months, today, zones, coverage)
    log(f"{len(todo)} tranche(s) à parcourir" + (f" ({len(coverage)} déjà faites)" if coverage else ""))
    for s in todo:
        budget = min(per_run, total - spent)
        if budget < MIN_SLICE_BUDGET:
            log(f"Plafond total atteint ({spent:.2f} $ sur {total:.2f} $) : tranches suivantes au prochain passage")
            worst = worst or 3
            break
        code, out = mire_api("POST", "runs", {"kind": s.run_kind, "zone": s.zone,
                                              "period_start": s.start.isoformat(), "period_end": s.end.isoformat()})
        run_id = out.get("run_id") if code == 0 and isinstance(out, dict) else None
        if run_id is None:
            log(f"Échec : passage non créé pour {s.label} ({str(out)[:300]})")
            worst = worst or 1
            continue
        code, cost = run_claude(slice_prompt(s, run_id, today), s.label, budget, model)
        spent += cost
        if code != 0:  # passage incomplet : clos en échec, la tranche sera reprise au prochain rattrapage
            mire_api("POST", f"runs/{run_id}/finish", {"status": "echec", "summary": "Passage interrompu"})
        worst = worst or code
    log(f"Terminé : {spent:.2f} $ dépensés")
    return worst


if __name__ == "__main__":
    sys.exit(main())
