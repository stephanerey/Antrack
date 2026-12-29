# CODEBASE_MAP

Carte de navigation courte, a adapter au projet. Ne documenter que les entrees durables : applications, services, donnees, integrations, build et zones sensibles. Le code reel reste la source finale.

Utiliser `CODEBASE_MAP.generated.md` pour reperer des candidats, puis lire les fichiers cibles. Regenerer uniquement si la structure a change :

```bash
python3 scripts/codex/generate_repo_map.py --root . --write
```

## Cibles personnalisées

- Dans `src/antrack/gui/`, `target_table.py` affiche le catalogue. Le dialogue `custom_object_dialog.py` et les actions `custom_object_actions.py` relient la saisie aux favoris et au profil.
- Dans `src/antrack/tracking/`, `custom_objects.py` valide les coordonnées et conserve les entrées par profil. `custom_ephemeris.py` lit les tables CSV et gère le cache HTTPS.
- `custom_tracking.py` associe chaque cible à sa source et définit la date de fin du pointage approximatif de Tianwen-2. `ephemeris_service.py` et `pass_predictions.py` appliquent ces définitions au suivi et aux prévisions.
