# SEO Odoo — règles du projet

Suite SEO et analytics pour Odoo 19 (alternative Semrush/Plausible dans l'ERP), par LPLG.
**Dépôt public, open source, LGPL-3** (`github.com/lplg-europe/seo-odoo`) : tout ce qui y
entre est visible de tous.

## Contenu

- `addons/seo_suite/` : crawl et audit, Search Console, GA4, mots-clés, DataForSEO,
  visibilité IA, recommandations IA, rapports PDF, cron (`data/ir_cron.xml`).
- `addons/seo_suite_website/` : pont `auto_install` vers Odoo Website (metas IA appliquées
  aux pages, 404 → redirection 301 `website.rewrite`).
- `addons/web_analytics/` : analytics sans cookie (routes publiques `/wa/script.js` et
  `/wa/collect` dans `controllers/main.py`), objectifs, entonnoirs, cohortes, disponibilité.
  Installable sans `seo_suite`.
- `mcp/server.py` : serveur MCP stdio (`audit_page`, `crawl_site`, `check_url`) branché par
  `.mcp.json` à la racine. Il importe `addons/seo_suite/crawler.py` directement.
- Pas de Makefile, de docker-compose ni de CI dans ce dépôt.

## Code

- Code, identifiants, commentaires, docstrings et textes visibles (`string=`, messages) en
  anglais. Pas de dossier `i18n/` aujourd'hui.
- Versions de manifeste au format `19.0.x.y.z` ; monter la version du module touché quand un
  champ, une vue ou des données changent.
- `crawler.py`, `dns_check.py`, `indexnow.py`, `dataforseo.py`, `google_api.py` et
  `ai_client.py` restent en **bibliothèque standard Python** : aucun import d'Odoo ni de
  paquet pip (seul `cryptography`, livré avec Odoo, signe le JWT Google). Le serveur MCP et
  la réutilisation hors Odoo en dépendent.
- Le crawler n'invente jamais d'URL : toute URL signalée vient du site audité
  (`TestNoUrlFabrication` dans `seo_suite/tests/test_crawler.py`).
- Une suggestion IA est stockée pour validation humaine, jamais publiée d'office.
- Une mesure d'état (score, rang, pourcentage) ne se somme pas dans un graphique ou un pivot :
  `aggregator="avg"` (`seo_suite/tests/test_aggregators.py`). Un taux groupé (CTR) est pondéré,
  jamais moyenné (`seo_suite/tests/test_weighted_ctr.py`).
- Un champ calculé en SQL brut sur l'id doit tenir sur un enregistrement non sauvé (`NewId`,
  bouton « Nouveau ») : voir `web_analytics/tests/test_new_record.py`.
- `seo_suite_website` n'écrit des metas que sur une page dont l'**hôte** correspond, jamais
  sur le seul chemin (`seo_suite_website/tests/test_page_match.py`).

## Tests

- Tests Odoo dans `addons/<module>/tests/`, classes `@tagged("standard", "at_install")`,
  `BaseCase` pour les fonctions pures, `TransactionCase` dès qu'il faut la base.
- **Jamais `from . import tests` dans le `__init__.py` d'un module** : Odoo les trouve seul.
  L'import écrivait une ligne `ERROR` (Importing test framework) à chaque chargement, ce qui
  faisait refuser les builds et déploiements LPLG (commit `76a9719`, 05/10/2026).
- Un nouveau fichier de test s'ajoute à `tests/__init__.py`.
- Chaque fichier de test commence par une docstring qui dit le bug ou la règle qu'il fige.
- Lancement : aucune commande dans ce dépôt. On passe par `lplg-odoo-sector-pack`
  (`make test module=seo_suite`, base de test séparée).

## Secrets et données

- Clés API (PageSpeed, DataForSEO, Anthropic, Gemini, IndexNow, compte de service Google) :
  uniquement dans `ir.config_parameter` (`seo_suite.*`, `models/res_config_settings.py`),
  jamais dans le dépôt.
- Aucune donnée client dans ce dépôt (règle de `lplg-odoo-sector-pack/README.md`) : il reste
  générique. Les sites de test sont fictifs ou publics.
- `web_analytics` ne stocke jamais l'adresse IP du visiteur (hachage salé, sel quotidien par
  défaut, `daily_salt_rotation`).

## Git

- Branche unique `main`, remote `origin` = `git@github.com:lplg-europe/seo-odoo.git`.
- Messages de commit : `feat: …` / `fix: …`, portée facultative (`feat(seo_suite): …`).
- `.codex/` n'est pas suivi : ne pas l'ajouter.

## Dépôts voisins

- `lplg-odoo-sector-pack` embarque ce dépôt en **sous-module** `seo-odoo/` : monté en
  `/mnt/seo-addons` (`docker-compose.yml`) et copié dans `/opt/lplg/seo-addons` (`Dockerfile`),
  chemin inscrit dans `addons_path` (`tools/entrypoint.sh`). `make seo-update` y tire le
  dernier `main` et committe la montée de version ; c'est son `git push` qui
  déploie. Un push ici ne déploie rien seul.
- `lplg-runbot` : `seo-odoo` a fait partie du premier runbot (instances de démo, sans tests,
  10/09/2026), démonté depuis.
- Sources Odoo 19 de référence en lecture seule : `../odoo`.
