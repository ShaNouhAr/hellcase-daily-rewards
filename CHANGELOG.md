# Historique des versions

## 4.1 — 27/11/2026

Steam a refait sa page de connexion. Le QR code y est maintenant une image intégrée de
41 × 41 pixels, et les anciens sélecteurs ne la trouvaient plus : le script s'arrêtait sur
« QR Code introuvable sur la page Steam ».

- Le QR code est cherché parmi toutes les images de la page, avec les anciennes interfaces en
  secours.
- Si la lecture échoue sur l'image d'origine, trop petite, elle est agrandie huit fois avant un
  second essai.
- Le QR code qui pointe vers `https://s.team/q/…` est retenu en priorité.

## 4.0 — 21/10/2026

Hellcase a changé l'interface de ses pages de caisses le 16/10/2026. Le script ne trouvait plus
le bouton d'ouverture, et il prenait le nouveau lien « Premium » du menu pour une restriction.

- Les caisses sont lues uniquement sur `/fr/dailyfree`, avec le délai restant et le niveau requis.
- Aucun clic sur un bouton qui affiche un prix ou une quantité différente de 1.
- L'ouverture est vérifiée : la caisse doit repasser en délai d'attente.
- Une caisse qui se libère dans moins de 15 minutes est attendue.
- `last_run.json` gagne les champs `version`, `next_at` et `error`.
- Verrou contre les exécutions simultanées, minuteur global de 45 minutes, profil Chrome jetable.
- Nouvelles options : `--dry-run`, `--no-wait`, `--probe-case`.

## Versions antérieures

Les versions 2.7 à 3.1 sont décrites dans l'historique git.
