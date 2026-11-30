"""Lanceur de l'agent côté serveur (agent/run_agent.py) : passages, plafonds de dépense, outils autorisés.
Un faux binaire « claude » remplace Claude Code : aucun appel réseau, aucune dépense."""

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("run_agent", ROOT / "agent" / "run_agent.py")
run_agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_agent)

FAKE_CLAUDE = """
import json, sys
args = sys.argv[1:]
with open(sys.argv[0] + ".calls", "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
                  "result": "Passage terminé", "total_cost_usd": COST}))
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    def make(cost: float) -> Path:
        script = tmp_path / "claude_fake.py"
        script.write_text(FAKE_CLAUDE.replace("COST", str(cost)), encoding="utf-8")
        monkeypatch.setenv("AGENT_CLAUDE_BIN", f"{Path(sys.executable).as_posix()} {script.as_posix()}")
        monkeypatch.setattr(run_agent, "mire_reachable", lambda: True)
        return Path(f"{script}.calls")
    return make


def calls(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_months_back_clamps_to_month_end():
    assert run_agent.months_back(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert run_agent.months_back(date(2026, 1, 15), 2) == date(2025, 11, 15)


def test_slices_per_kind_and_zone():
    today = date(2026, 11, 24)
    decouverte = run_agent.slices("decouverte", 24, today, list(run_agent.ZONES), [])
    assert [(s.zone, s.start, s.end) for s in decouverte] == [
        (z, date(2026, 11, 10), today) for z in ("france", "europe", "monde")]
    prompt = run_agent.slice_prompt(decouverte[1], 42, today)
    assert "Zone : **europe**" in prompt and "du 10 novembre 2026 au 24 novembre 2026" in prompt
    assert "run_id = 42" in prompt and "mardi 24 novembre 2026" in prompt

    # Rattrapage : mois calendaires complets (bornes stables), zones en alternance, tranches faites sautées
    done = [{"zone": "france", "period_start": "2026-10-01", "period_end": "2026-10-31"}]
    todo = run_agent.slices("rattrapage", 2, today, ["france", "monde"], done)
    assert [(s.zone, s.start, s.end) for s in todo] == [
        ("monde", date(2026, 10, 1), date(2026, 10, 31)), ("france", date(2026, 9, 1), date(2026, 9, 30)),
        ("monde", date(2026, 9, 1), date(2026, 9, 30))]
    assert len(run_agent.slices("rattrapage", 24, today, list(run_agent.ZONES), [])) == 72

    offres, _ = run_agent.single_prompt("offres", today)
    assert "Welcome to the Jungle" in offres
    recherche, label = run_agent.single_prompt("recherche", today)
    assert label == "recherche partant des offres" and '"kind": "recherche"' in recherche
    assert recherche.endswith("Date du jour : mardi 24 novembre 2026.")


@pytest.fixture
def fake_mire(monkeypatch):
    """API de l'agent simulée : passages créés et clos, tranches déjà faites."""
    state = {"coverage": [], "runs": [], "finished": []}

    def api(method, path, body=None):
        if (method, path) == ("GET", "coverage"):
            return 0, state["coverage"]
        if (method, path) == ("POST", "runs"):
            state["runs"].append(body)
            return 0, {"run_id": len(state["runs"])}
        if method == "POST" and path.endswith("/finish"):
            state["finished"].append((path, body))
            return 0, {}
        return 1, None

    monkeypatch.setattr(run_agent, "mire_api", api)
    return state


def test_only_web_and_mire_api_tools():
    tools = run_agent.allowed_tools().split(",")
    assert "Bash" not in tools and all(not t.startswith("Bash(") or "agent/mire_api.py" in t for t in tools)
    assert "Edit(agent/tmp/**)" in tools


def test_budget_per_run_and_total(fake_claude, fake_mire, monkeypatch):
    calls_file = fake_claude(cost=1.8)
    monkeypatch.setenv("AGENT_MAX_BUDGET_USD", "2")
    monkeypatch.setenv("AGENT_TOTAL_BUDGET_USD", "3")
    monkeypatch.setenv("AGENT_MODEL", "claude-sonnet-5-5")
    code = run_agent.main(["rattrapage", "--months", "3", "--zones", "france"])
    made = calls(calls_file)
    # 1re tranche : plafond 2 $ ; 2e : ce qui reste (1,20 $) ; 3e : annulée (plafond total atteint)
    assert [c[c.index("--max-budget-usd") + 1] for c in made] == ["2.00", "1.20"]
    assert all(c[c.index("--model") + 1] == "claude-sonnet-5-5" for c in made)
    assert all("--output-format" in c and c[c.index("--output-format") + 1] == "json" for c in made)
    assert code == 3
    # Chaque tranche lancée a son passage, avec sa zone et sa période (mémoire des tranches faites)
    assert [r["zone"] for r in fake_mire["runs"]] == ["france", "france"]
    assert all(r["kind"] == "approfondi" and r["period_start"].endswith("-01") for r in fake_mire["runs"])
    assert fake_mire["finished"] == []  # passages réussis : clos par l'agent lui-même


def test_rattrapage_skips_covered_slices_and_closes_failed_runs(fake_claude, fake_mire, monkeypatch):
    calls_file = fake_claude(cost=0.1)
    monkeypatch.setattr(run_agent, "run_claude", lambda *a: (1, 0.1))  # passage interrompu
    start, end = run_agent.month_bounds(date.today(), 1)
    fake_mire["coverage"] = [{"zone": z, "period_start": start.isoformat(), "period_end": end.isoformat()}
                             for z in ("france", "europe")]
    assert run_agent.main(["rattrapage", "--months", "1"]) == 1
    assert [r["zone"] for r in fake_mire["runs"]] == ["monde"]
    assert fake_mire["finished"] == [("runs/1/finish", {"status": "echec", "summary": "Passage interrompu"})]
    assert not calls_file.exists()


def test_single_run_succeeds(fake_claude, monkeypatch):
    calls_file = fake_claude(cost=0.4)
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_MAX_BUDGET_USD", raising=False)
    assert run_agent.main(["offres"]) == 0
    [args] = calls(calls_file)
    assert "--model" not in args and args[args.index("--max-budget-usd") + 1] == "5.00"


def test_unreachable_mire_stops_before_spending(monkeypatch):
    monkeypatch.setattr(run_agent, "mire_reachable", lambda: False)
    monkeypatch.setattr(run_agent, "run_claude", lambda *a: pytest.fail("aucun passage sans Mire"))
    assert run_agent.main(["decouverte"]) == 1
