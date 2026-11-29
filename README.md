# Hellcase Daily Rewards

Ouvre automatiquement, une fois par jour, les caisses gratuites d'un compte
[Hellcase](https://hellcase.com), puis relève le solde et la valeur de l'inventaire.
Le script pilote un Chromium sans interface (Selenium) et se connecte avec votre
compte Steam par QR code.

## Fonctionnement

1. Charge la session enregistrée (`cookies.json`). Si elle est absente ou expirée, affiche un
   QR code Steam dans le terminal.
2. Lit les caisses gratuites du compte sur `/fr/dailyfree`, avec, pour chacune, le niveau requis
   et le délai restant.
3. Ouvre chaque caisse disponible et vérifie l'ouverture : la caisse doit repasser en délai
   d'attente. Si une caisse se libère dans moins de 15 minutes, le script l'attend.
4. Relève le solde et la valeur de l'inventaire. La devise est détectée automatiquement.
5. Rafraîchit `cookies.json`, écrit un résumé dans `last_run.json` et, si c'est configuré, envoie
   un rapport sur Discord.

Garde-fous :
- le script ne clique que sur les cartes de `/fr/dailyfree` ;
- il refuse tout bouton qui affiche un prix ou une quantité différente de 1 ;
- un verrou empêche deux exécutions simultanées ;
- un minuteur global coupe un run bloqué au bout de 45 minutes ;
- chaque run utilise un profil Chrome jetable.

## Prérequis

- Linux (testé sous Debian et Ubuntu), Python 3.9 ou plus récent
- Chromium et chromedriver
- La bibliothèque système `zbar`, qu'utilise `pyzbar` pour lire le QR code
- Un compte Hellcase relié à Steam et l'application Steam mobile, pour valider la connexion

## Installation

```bash
sudo apt install chromium chromium-driver libzbar0 python3-pip
git clone https://github.com/ShaNouhAr/hellcase-daily-rewards.git
cd hellcase-daily-rewards
pip install -r requirements.txt
```

Sur Debian 12 et les distributions qui protègent le Python système, ajoutez
`--break-system-packages` à la commande `pip`, ou utilisez un environnement virtuel.

## Première connexion

Lancez le script dans un terminal interactif :

```bash
python3 hellcase_auto.py
```

Le QR code de connexion Steam s'affiche dans le terminal. Scannez-le avec l'application Steam
mobile. La session est enregistrée dans `cookies.json`, puis réutilisée et rafraîchie à chaque
exécution. Il faudra refaire cette étape seulement le jour où Steam ou Hellcase invalide la
session.

## Exécution quotidienne

Exemple avec cron (`crontab -e`), tous les jours à 9 h :

```cron
0 9 * * * cd /chemin/vers/hellcase-daily-rewards && /usr/bin/python3 hellcase_auto.py >> /var/log/hellcase_auto.log 2>&1
```

Sous cron, il n'y a pas de terminal pour afficher un QR code. Si la session a expiré, le script
s'arrête proprement avec le code 2, inscrit `abort_tty` dans `last_run.json` et envoie une alerte
Discord si elle est configurée. Il suffit alors de relancer le script une fois à la main
(voir [Première connexion](#première-connexion)).

## Options

| Option | Effet |
|---|---|
| `--dry-run` | Lit l'état des caisses sans rien ouvrir. N'écrit aucun fichier et n'envoie rien sur Discord. |
| `--probe-case SLUG` | Avec `--dry-run` : diagnostic détaillé d'une seule caisse (par exemple `newbie`). |
| `--no-wait` | N'attend pas une caisse qui se libère dans moins de 15 minutes. |
| `--headful` | Affiche la fenêtre Chrome (débogage). |
| `--version` | Affiche la version. |

## Notifications Discord (facultatif)

Créez un webhook sur le salon voulu (Modifier le salon → Intégrations → Webhooks), puis
`config.json` à partir de `config.example.json` :

```json
{
  "discord_webhook_url": "https://discord.com/api/webhooks/…"
}
```

La variable d'environnement `DISCORD_WEBHOOK_URL`, si elle est définie, l'emporte sur le fichier.
Sans l'une ni l'autre, les notifications sont simplement désactivées.

Le rapport donne :
- l'état de chaque caisse : ouverte, ignorée ou en erreur ;
- le solde et la valeur de l'inventaire ;
- une alerte quand la session doit être renouvelée.

La devise est détectée sur la page. Pour la forcer, utilisez la clé `currency_symbol` de
`config.json` ou la variable `HELLCASE_CURRENCY`.

## Fichiers

| Fichier | Contenu | Versionné |
|---|---|---|
| `hellcase_auto.py` | Script principal | oui |
| `discord_notify.py` | Envoi des rapports Discord | oui |
| `config.example.json` | Modèle de configuration | oui |
| `cookies.json` | Session Hellcase et Steam | **non** |
| `config.json` | Adresse du webhook Discord | **non** |
| `last_run.json` | Résumé du dernier run | non |

`last_run.json` tient sur une ligne. Il est pensé pour un tableau de bord, Glance par exemple.
Il contient :
- l'heure du run et la version ;
- un statut : `ok`, `abort_tty` (session à renouveler sans terminal) ou `abort_qr` (QR code
  introuvable) ;
- l'état de chaque caisse : `o` ouverte, `s` ignorée, `e` erreur ;
- le solde, la valeur de l'inventaire et la devise.

## Codes de sortie

| Code | Signification |
|---|---|
| 0 | Run terminé, ou abandonné parce qu'un autre run était déjà en cours |
| 1 | Erreur : dépendance manquante, Chromium introuvable, QR code introuvable, minuteur dépassé |
| 2 | Session à renouveler alors qu'aucun terminal n'est disponible (cron), ou `--dry-run` sans session valide |

## Dépannage

- **« Unable to obtain driver for chrome »** : installez `chromium` et `chromium-driver`.
- **« QR Code introuvable sur la page Steam »** : Steam a changé sa page de connexion. Mettez le
  script à jour (corrigé en v4.1).
- **« Session expirée » à chaque run sous cron** : relancez le script une fois dans un terminal
  pour rescanner le QR code.
- **Une caisse n'est pas ouverte** : elle est en délai d'attente ou demande un niveau supérieur.
  `python3 hellcase_auto.py --dry-run` affiche l'état de chaque caisse.
- **Hellcase a changé son interface** : `--dry-run --probe-case <slug>` montre ce que le script
  voit sur la page de la caisse.

## Sécurité

`cookies.json` donne accès à votre compte Hellcase : ne le partagez pas. Il est exclu du dépôt
par `.gitignore`, comme `config.json`. Si vous pensez qu'il a fuité, déconnectez les sessions
depuis Hellcase et Steam, puis refaites la première connexion.

## Avertissement

Automatiser des actions sur Hellcase peut être contraire à ses conditions d'utilisation.
Utilisez ce script à vos risques. Il est fourni tel quel, sans garantie.

## Versions

Voir [CHANGELOG.md](CHANGELOG.md).
