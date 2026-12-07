# Agent de découverte : API et lancement

Mire fonctionne en trois processus : **découverte** des entreprises (cet agent, chaque lundi), **collecte**
quotidienne des offres (Mire, sans LLM) et **pertinence** par utilisateur (Mire). L'agent (Claude Code, lancé
en local) trouve les entreprises qui ont levé des fonds (France, Europe, monde) et l'identifiant de leur ATS, et les écrit
dans Mire via une API protégée par jeton. Le processus est décrit dans [processus-recherche.md](processus-recherche.md) ; les consignes
données à l'agent sont dans [`agent/prompt.md`](../agent/prompt.md).

## Côté serveur (production)

En production, l'agent tourne dans des jobs Container Apps planifiés (`mire-agent-decouverte`,
`mire-agent-recherche`, `mire-agent-offres`), avec un plafond de dépense par passage : voir « Agent de recherche planifié » dans
[deploiement-azure.md](deploiement-azure.md). Le lanceur `agent/run_agent.py` (Linux, macOS ou Windows) fait la
même chose que `run-agent.ps1`, sans démarrer docker compose :

```sh
MIRE_URL=https://<domaine> MIRE_AGENT_TOKEN=… ANTHROPIC_API_KEY=… python agent/run_agent.py decouverte
python agent/run_agent.py rattrapage --months 6   # AGENT_TOTAL_BUDGET_USD plafonne l'ensemble
python agent/run_agent.py offres
python agent/run_agent.py recherche   # entreprises inconnues, trouvées par leurs offres
```

**Zones et tranches** : la découverte couvre trois zones, `france`, `europe` (hors France) et `monde` (hors
Europe, en priorité les entreprises qui recrutent en Europe ou en télétravail). `decouverte` parcourt les deux
dernières semaines pour chaque zone ; `rattrapage` parcourt les **24 derniers mois** par mois calendaire, du plus
récent au plus ancien, les zones en alternance. Le lanceur crée lui-même chaque passage avec sa zone et sa période ;
un passage terminé est mémorisé (`GET coverage`) et n'est jamais refait, un passage interrompu (plafond de
dépense, erreur) est clos en échec et repris au rattrapage suivant. Le job planifié `rattrapage` (samedi) avance
ainsi de quelques tranches par semaine, dans la limite de `AGENT_TOTAL_BUDGET_USD`.

**Import YC (sans agent ni LLM)** : chaque semaine, le job quotidien met en file `import_yc` (`backend/app/yc.py`) :
entreprises Y Combinator des promotions des 24 derniers mois, actives et qui recrutent, dans le monde entier
(annuaire public republié par yc-oss). `YC_REGIONS` (ex. `Europe,Remote`) restreint aux régions voulues,
`YC_IMPORT=false` désactive l'import. À la main : `python -m app.jobs yc`.

**Boards des fonds (sans agent ni LLM)** : chaque semaine, `import_vc_boards` (`backend/app/vc_boards.py`) lit les
job boards Getro des fonds (sources `vc_board` : General Catalyst, Accel, Insight, Khosla, Coatue, Thrive, Menlo,
8VC par défaut ; l'agent peut en ajouter). Une page publique par entreprise du portefeuille donne son stade de
levée, son type (privée / cotée) et ses offres actives : Mire garde les entreprises privées qui recrutent, de Seed
à Série X, fondées il y a 12 ans au plus (`VC_FOUNDED_YEARS`), et lit le lien vers leur ATS sur une de leurs
offres. Pages publiques seulement, robots.txt respecté, une page par seconde et par board. À la main :
`python -m app.jobs vc-boards` ; `VC_BOARDS_IMPORT=false` désactive l'import.

**Levées dans la presse (Gemini)** : chaque jour, `import_funding_news` (`backend/app/funding_news.py`) lit les
flux RSS des sources `funding_radar` (TechCrunch Venture, Crunchbase News, Tech.eu, Sifted, SiliconANGLE, Tech
Funding News, Maddyness, FrenchWeb par défaut), filtre les articles de levée par mots-clés, et Gemini (modèles bon
marché) en extrait les levées en capital d'entreprises privées. Une entreprise inconnue est créée ; une levée plus
récente que celle connue la remplace. Premier passage : `FUNDING_BACKFILL_PAGES` pages d'archives par flux (5).
À la main : `python -m app.jobs levees [--pages N]` ; `FUNDING_NEWS=false` désactive la lecture.

**Couverture** : `python -m app.jobs couverture` mesure, sur un jeu de contrôle d'entreprises qui ont levé et
recrutent (`backend/app/coverage.py`, jamais ajoutées à la main), lesquelles la découverte a trouvées seule, avec
un ATS lisible et des offres.

**Passage « recherche »** : la découverte par les levées rate les entreprises dont la levée est ancienne ou
discrète, mais qui recrutent aujourd'hui les profils des utilisateurs. Ce passage part des rôles et compétences
des profils (anonymisés), cherche les offres correspondantes (ATS, Welcome to the Jungle, tableaux d'offres des
fonds) et enregistre les entreprises inconnues, avec leur ATS s'il est lisible (Mire collecte alors toutes leurs
offres) ou leurs offres pertinentes sinon. Consignes : [`agent/prompt-recherche.md`](../agent/prompt-recherche.md).

## Mise en place (poste local)

1. Dans `.env` : `AGENT_TOKEN=<jeton aléatoire>` (par exemple `openssl rand -base64 32`), puis
   `docker compose up -d backend`. Sans jeton, l'API de l'agent répond 503.
2. Tester : `uv run --no-project python agent/mire_api.py GET context` (depuis la racine du dépôt).
3. Planifier (chaque lundi à 7h43, rattrapé au réveil si le PC était éteint) :
   `powershell -ExecutionPolicy Bypass -File agent\install-task.ps1`
4. Passage à la demande : `powershell -ExecutionPolicy Bypass -File agent\run-agent.ps1`
   (ou `-Kind approfondi`). Journal : `agent\logs\`.

`run-agent.ps1` démarre Mire (docker compose dans WSL) s'il ne répond pas, puis lance
`claude -p` avec des outils limités : recherche web, lecture de pages, écriture de fichiers dans `agent/tmp/`
et `agent/mire_api.py`. Aucune autre commande n'est autorisée.

**Passage « offres »** (`-Kind offres`, chaque jeudi avec `install-task.ps1`) : beaucoup d'entreprises publient
leurs offres ailleurs que sur un ATS que Mire lit seul (Ashby, Lever, Greenhouse, Recruitee, Teamtailor, Personio, Workable, Gem,
YC) :
Welcome to the Jungle, page Notion, page carrières du site, Workable… L'agent lit alors leur page d'offres
publique, enregistre les offres tech ouvertes (`POST jobs`, `source` = la plateforme), ferme celles qui ont
disparu et marque l'entreprise vérifiée. Il lit les pages comme un visiteur : jamais d'API privée ni de clé.
S'il trouve un ATS lisible, il l'enregistre et Mire prend le relais chaque jour. Consignes :
[`agent/prompt-offres.md`](../agent/prompt-offres.md).

**Contre la production** (Azure, voir [deploiement-azure.md](deploiement-azure.md)) : définir `MIRE_URL`
(`https://<domaine>`) et `MIRE_AGENT_TOKEN` (secret `agent-token` du Key Vault). Avec une URL distante, le
script ne démarre pas docker compose, et le jeton du `.env` local n'est jamais envoyé. Une URL distante doit
être en `https://`. La fin de passage (`runs/{id}/finish`) évalue tout de suite les offres ajoutées, en au plus
`FINISH_BUDGET_S` secondes (90 par défaut). Le reste passe par la file de tâches.

## Sécurité
- Jeton `Authorization: Bearer <AGENT_TOKEN>`, comparé en temps constant ; la session LinkedIn ne donne pas
  accès à cette API, et le jeton ne donne pas accès au reste de l'API.
- Aucune suppression. Une source n'est jamais désactivée par l'agent. Une entreprise existante n'est que
  complétée (champs vides) : ce qu'un utilisateur a saisi est conservé.
- L'agent ne voit ni nom ni e-mail : les profils sont fournis sous la forme « Utilisateur <id> ».
- L'agent ne touche à aucune donnée propre à un utilisateur (statut, note, profil) : Mire évalue les offres
  pour chaque utilisateur, avec son profil.
- Tout contenu web lu par l'agent est une donnée, jamais une instruction (rappelé dans le prompt).

## Routes (`/api/agent/...`)

| Méthode | Chemin | Rôle |
|---|---|---|
| GET | `context?zone=&offres=` | Sources actives, entreprises (ATS, pays, vérification), offres déjà vues, profils anonymisés, derniers passages ; `zone` (france, europe, monde) filtre les entreprises, `offres=false` omet les offres |
| POST | `runs` `{kind: decouverte\|approfondi\|manuel\|offres\|recherche, zone?, period_start?, period_end?}` | Début d'un passage -> `run_id` (la zone et la période d'une tranche de découverte sont mémorisées) |
| GET | `coverage` | Tranches de découverte (zone, période) terminées : le rattrapage ne les refait pas |
| POST | `runs/{id}/finish` `{status, jobs_seen, companies_checked, summary, errors}` | Fin : Mire évalue les offres ajoutées pour chaque utilisateur et renvoie le résumé (top 5 par utilisateur) |
| POST | `companies/bulk` `{companies: [...], run_id}` | Jusqu'à 100 entreprises en un appel (même règle que `companies`) |
| POST | `companies` | Crée l'entreprise, ou complète les champs vides d'une existante (même nom ou même site) |
| POST | `companies/{id}/check?run_id=` | Mire lit la liste des offres de l'ATS (Ashby, Lever, Greenhouse, Recruitee, Teamtailor, Personio, Workable, Gem, YC) : ouvertes, fermées, nouvelles |
| POST | `companies/{id}/ats` `{ats, slug}` | Mire teste l'identifiant ; enregistré seulement s'il fonctionne et contient les offres de cette entreprise (une valeur cassée peut être remplacée) |
| POST | `companies/{id}/checked` `{no_relevant_jobs}` | Vérifiée (sans offre pertinente : pas revérifiée au prochain passage) |
| POST | `jobs` | Ajoute une offre (dédoublonnée : 409 avec `existing_id` ; non vérifiée ouverte et publiée il y a plus de 2 mois : 422) |
| POST | `jobs/{id}/close?run_id=` | Offre disparue de la liste de l'entreprise : fermée |
| POST | `sources` | Ajoute une source (ajoutée par : agent) ; existante : complète seulement l'URL vide |
| PATCH | `sources/{id}` `{query, notes_append, used}` | Complète une source (URL vide, notes ajoutées à la suite) |

Champs d'une offre (`POST jobs`) : `company_id`, `title`, `url`, `location`, `work_mode`
(sur_site | hybride | remote), `travel`, `role_type`, `seniority`, `salary`, `stack`, `summary` (texte complet),
`published_on`, `open_verified`, `ats_job_id`, `source_id`, `run_id`.

Avec `agent/mire_api.py`, le chemin s'écrit sans « / » initial (Git Bash convertirait `/context` en chemin
Windows) ; un corps long peut être passé par fichier : `@agent/tmp/offre.json` (seul dossier autorisé).
