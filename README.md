# Starlink Train Alert

Recevez une notification sur votre téléphone **environ 15 minutes avant** qu'un
« Starlink train » (la file de satellites d'un lancement récent) passe de façon
**visible** au-dessus de chez vous, la nuit.

Aucun serveur à gérer et aucune application à publier sur un store : un script
Python calcule les passages, puis programme les notifications chez
[ntfy](https://ntfy.sh), une application de notifications gratuite (Android et iPhone).

## Comment ça marche

1. Le script télécharge chez [CelesTrak](https://celestrak.org) les orbites des
   objets lancés ces 30 derniers jours (format OMM/JSON, groupe `last-30-days`)
   et garde les satellites Starlink encore bas (moins de 450 km), donc encore
   groupés en train et brillants.
2. Pour les 30 prochaines heures, toutes les 20 s, il calcule pour chaque
   satellite sa hauteur dans votre ciel et s'il est éclairé par le Soleil, et
   vérifie que vous êtes bien dans la nuit (Soleil plus de 6° sous l'horizon).
3. Un passage est retenu quand **au moins 5 satellites du même lancement** sont
   visibles **en même temps** à plus de **20°** au-dessus de l'horizon.
4. Pour chaque passage, il programme chez ntfy une notification qui partira
   15 minutes avant, par exemple :
   > **Starlink train à 18:42 (dans ~15 min)**
   > Lancement 2026-215 : jusqu'à 18 satellites visibles en même temps (24 au total).
   > Apparition 18:42 vers le ONO (292°), hauteur max 64° vers le NNE, fin 18:47 vers le E.
   > Durée ~5 min.
5. Le script tourne toutes les 4 heures (GitHub Actions). À chaque exécution,
   les horaires sont recalculés avec les orbites les plus récentes, et la
   notification programmée est **remplacée** (pas de doublon).

## Installation (environ 10 minutes)

### 1. Installer ntfy sur le téléphone

* Android : [Google Play](https://play.google.com/store/apps/details?id=io.heckel.ntfy) ou F-Droid.
* iPhone : [App Store](https://apps.apple.com/app/ntfy/id1625396347).

Dans l'application, touchez **+** et abonnez-vous à un sujet au nom long et
difficile à deviner, par exemple `starlink-antoine-7f3k9q2x`. Sur ntfy.sh, les
sujets sont publics : n'importe qui connaissant le nom peut lire les messages,
d'où l'intérêt d'un nom imprévisible.

Sur Android, réglez les notifications de ce sujet en priorité haute si vous
voulez qu'elles sonnent même en mode discret.

### 2. Mettre le code sur GitHub

1. Créez un dépôt **privé** sur GitHub (par exemple `starlink-train-alert`).
2. Envoyez-y tout le contenu de ce dossier, y compris le dossier caché
   `.github/workflows/`.

### 3. Renseigner votre position et votre sujet ntfy

Dans le dépôt : **Settings → Secrets and variables → Actions → New repository secret**.

| Secret | Exemple | Rôle |
|---|---|---|
| `LAT` | `48.8566` | Latitude en degrés décimaux |
| `LON` | `2.3522` | Longitude en degrés décimaux (négative à l'ouest de Greenwich) |
| `NTFY_TOPIC` | `starlink-antoine-7f3k9q2x` | Le sujet choisi à l'étape 1 |

Vous trouvez vos coordonnées dans Google Maps (clic droit sur votre maison, puis
cliquez sur les chiffres pour les copier).

Réglages facultatifs, dans l'onglet **Variables** de la même page :

| Variable | Défaut | Effet |
|---|---|---|
| `LEAD_MIN` | `15` | Minutes d'avance de la notification |
| `MIN_ELEV` | `20` | Hauteur minimale au-dessus de l'horizon (degrés). Mettez 30 si l'horizon est encombré. |
| `MIN_SATS` | `5` | Satellites visibles en même temps pour parler de « train » |
| `MAX_ALT_KM` | `450` | Altitude max des satellites. Montez à 550 pour inclure des trains plus vieux et plus pâles. |
| `ALT_M` | `100` | Votre altitude en mètres |

### 4. Tester

Onglet **Actions → Starlink train alert → Run workflow** :

* `test` envoie une notification de test : vérifiez qu'elle arrive sur le téléphone.
* `dry-run` affiche dans le journal les passages prévus, sans rien envoyer.
* `normal` fait la même chose que l'exécution automatique.

Ensuite il n'y a plus rien à faire : le workflow tourne tout seul toutes les 4 heures.

> Note : GitHub met en pause les workflows planifiés d'un dépôt sans aucune
> activité depuis 60 jours (il prévient par e-mail). Il suffit alors de cliquer
> sur « Enable workflow » dans l'onglet Actions.

## Autre option : le faire tourner sur un ordinateur ou un Raspberry Pi

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# Voir les passages des 30 prochaines heures sans notifier
python starlink_train_alert.py --lat 48.8566 --lon 2.3522 --dry-run

# Notification de test
python starlink_train_alert.py --topic starlink-antoine-7f3k9q2x --test-notification
```

Puis, dans `crontab -e` (toutes les 4 heures) :

```
17 */4 * * * cd /chemin/starlink-train-alert && LAT=48.8566 LON=2.3522 NTFY_TOPIC=starlink-antoine-7f3k9q2x .venv/bin/python starlink_train_alert.py >> alert.log 2>&1
```

`python starlink_train_alert.py --help` liste toutes les options.

## Limites à connaître

* **Les trains sont visibles surtout pendant 1 à 2 semaines après un lancement**,
  et seulement peu après le coucher ou avant le lever du Soleil : plus tard dans
  la nuit, les satellites sont dans l'ombre de la Terre. En hiver en France,
  cela donne surtout des passages entre 17 h et 19 h 30 et entre 6 h et 8 h.
  Il peut donc se passer des semaines sans aucune alerte : c'est normal.
* Les orbites d'un train tout juste lancé évoluent vite, et CelesTrak ne publie
  les premières orbites qu'environ un jour après le lancement. L'horaire peut
  être décalé de quelques minutes : la notification 15 minutes avant laisse de
  la marge, et elle est recalculée toutes les 4 heures.
* La météo n'est pas prise en compte.
* La luminosité n'est pas calculée : le filtre d'altitude (450 km) sert à ne
  garder que les satellites encore bas, donc brillants.
* CelesTrak limite les téléchargements à un par mise à jour (environ toutes les
  2 h) et par adresse IP. Les serveurs GitHub sont partagés : si CelesTrak
  répond 403, l'exécution s'arrête sans rien casser, les notifications déjà
  programmées restent en place, et l'exécution suivante (4 h plus tard) réessaie.

## Fichiers

* `starlink_train_alert.py` : le calcul et l'envoi des notifications.
* `requirements.txt` : dépendances Python (Skyfield, avec les éphémérides
  embarquées via `skyfield-data`, donc aucun autre téléchargement).
* `.github/workflows/starlink-alert.yml` : l'exécution automatique sur GitHub.
