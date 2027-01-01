# Reencodearr

Reencodearr réencode votre bibliothèque de séries et de films en HEVC (H.265) pour gagner de la place, en répartissant
le travail sur les GPU NVIDIA ou Intel de une ou plusieurs machines. Il s'intègre à Sonarr et Radarr.

## Lancer le hub (Docker)

```bash
docker run -d --name reencodearr --restart unless-stopped \
  -p 8095:8095 \
  -e PUBLIC_URL=http://IP-DU-SERVEUR:8095 \
  -v /chemin/vers/series:/series \
  -v /chemin/vers/films:/movies \
  -v /chemin/vers/reencodearr-data:/data \
  ghcr.io/romain350/reencodearr:latest
```

Ou avec Docker Compose : téléchargez [`docker-compose.yml`](docker-compose.yml) et [`.env.example`](.env.example)
(à renommer en `.env` et à remplir), puis `docker compose up -d`.

Ouvrez ensuite `http://IP-DU-SERVEUR:8095` : un assistant crée le compte administrateur et propose de configurer Sonarr,
Radarr et les clés d'affiches.

## Ajouter une machine d'encodage (agent)

Dans l'onglet **Hosts → Ajouter un host**, choisissez Linux, Windows ou Windows non persistant, puis copiez la
commande affichée sur la machine qui a le GPU. Elle installe l'agent et l'enregistre auprès du hub.

Une machine hors de chez vous (ami, famille) passe par une adresse publique séparée, avec reprise des transferts
après une coupure : voir [Hosts à distance](docs/GUIDE.md#hosts-à-distance-amis-famille).

Pour un agent en Docker (machine Linux avec le NVIDIA Container Toolkit), utilisez
[`docker-compose.agent.yml`](docker-compose.agent.yml) avec un code d'enrôlement obtenu dans le même onglet.

## Comment ça marche

1. Le **hub** analyse vos dossiers et affiche chaque série et chaque film avec son poids et son codec.
2. Vous sélectionnez ce qu'il faut encoder ; les fichiers partent dans une file d'attente.
3. Chaque **agent** prend un fichier, l'encode sur son GPU (NVIDIA NVENC, Intel Quick Sync ou AMD), vérifie le résultat et le renvoie au hub.
4. Le hub contrôle le fichier (durée, pistes, langues, gain), remplace l'original, puis peut prévenir Sonarr ou Radarr.

Audio, sous-titres et chapitres sont copiés tels quels (sauf les sous-titres dont le codec est inconnu de FFmpeg, qu'il ne sait pas écrire, et les jaquettes intégrées). L'onglet **Statistiques** montre l'espace gagné.
Plus de détails : [guide complet](docs/GUIDE.md).

## API pour les outils tiers (lecture seule)

Pour Leanarr, Homepage ou un script, le hub (1.44.0 ou plus récent) expose une petite API JSON en lecture seule,
comme celle de Sonarr et Radarr.

- **Clé d'API** : créée au premier démarrage, visible dans **Paramètres → API pour les outils tiers**, avec un bouton
  « Régénérer » (l'ancienne clé est alors refusée tout de suite).
- Elle se passe dans l'en-tête `X-Api-Key` (conseillé) ou en paramètre `?apikey=` (pratique pour un widget, mais elle
  apparaît alors dans les journaux d'accès).
- Elle n'ouvre **que** les routes `GET /api/v1/*` ci-dessous : aucune action, aucun réglage, aucune autre route de
  l'interface. Une session web ouverte (cookie) peut aussi les lire. Pour proposer un réencodage, voir la clé
  écriture plus bas.
- Ces routes ne passent pas par le relais des hosts à distance : seulement sur le réseau local.

| Route | Réponse |
| --- | --- |
| `GET /api/v1/status` | `appName`, `version`, `paused`, `queued`, et `agents` : `name`, `state` (`working`, `available`, `paused`, `disabled`, `updating`, `offline`, `sleeping`, `waking`), `online`, `enabled`, `version`, `running`, `lastSeen` |
| `GET /api/v1/items?type=movie\|episode&since=<date>` | Liste des fichiers réencodés (du plus ancien au plus récent). `type` et `since` sont facultatifs ; `since` : date ISO 8601 (`2026-12-01`, `2026-12-01T20:00:00Z`) ou horodatage Unix |
| `GET /api/v1/items/{source}/{arrId}` | La fiche d'un seul titre (`source` = `radarr` ou `sonarr`), ou **404** s'il n'a pas été réencodé |
| `GET /api/v1/stats` | `items`, `movies`, `episodes`, `sizeBefore`, `sizeAfter`, `saved` (octets), `savedPercent`, `vmafAverage`, `vmafMeasured` |
| `GET /api/v1/queue?limit=200` | `paused`, `queued`, `running`, et `items` : ce qui est en cours puis en attente, dans l'ordre de passage |

Une fiche de `items` :

```json
{
  "source": "sonarr", "arrId": 1001, "type": "episode", "title": "Lost",
  "path": "/series/Lost/Season 01/Lost - S01E01 - HEVC.mkv",
  "arrPath": "/tv/Lost/Season 01/Lost - S01E01 - HEVC.mkv",
  "originalPath": "/series/Lost/Season 01/Lost - S01E01 - x264-GRP.mkv",
  "sizeBefore": 2147483648, "sizeAfter": 644245094, "savedPercent": 70.0,
  "codecBefore": "h264", "codecAfter": "hevc",
  "resolution": "1080p", "width": 1920, "height": 1080,
  "audioLanguages": ["fre", "eng"], "vmaf": 95.12,
  "finishedAt": "2026-12-17T21:04:11Z"
}
```

- `arrId` : `episodeFileId` pour Sonarr, `movieId` pour Radarr. Le hub relie les fichiers à Sonarr et Radarr toutes les
  10 min (et revoit chaque lien toutes les 6 h) : un fichier tout juste remplacé reçoit son identifiant dans les
  15 min environ. Il reste `null` si Sonarr ou Radarr ne connaissent pas le fichier (bonus d'un film, série absente).
- `path` est le chemin vu par le hub, `arrPath` celui vu par Sonarr ou Radarr.
- `vmaf` : mesuré selon le réglage VMAF (chaque fichier par défaut depuis la version 1.50.0), `null` si le fichier n'a
  pas été mesuré. `codecBefore` est `null` pour les
  fichiers réencodés avant la version 1.44.0 (le hub ne le gardait pas).
- Un fichier remplacé depuis par Sonarr ou Radarr (autre version téléchargée) n'apparaît plus.

Exemples :

```bash
KEY=la-cle-copiee-dans-les-parametres
curl -s -H "X-Api-Key: $KEY" http://IP-DU-SERVEUR:8095/api/v1/status
curl -s -H "X-Api-Key: $KEY" "http://IP-DU-SERVEUR:8095/api/v1/items?type=movie&since=2026-12-01"
curl -s -H "X-Api-Key: $KEY" http://IP-DU-SERVEUR:8095/api/v1/items/radarr/31     # 404 : pas réencodé
curl -s "http://IP-DU-SERVEUR:8095/api/v1/stats?apikey=$KEY"
```

### Proposer un réencodage (clé écriture)

Une seconde clé, **écriture**, est affichée au même endroit (avec son propre bouton « Régénérer »). Elle permet à un
outil de **proposer** le réencodage d'un fichier au lieu de le retélécharger. Le hub ne lance rien seul : la demande
attend dans l'onglet **File** (bloc « Demandes des outils tiers », et une alerte dans l'en-tête) jusqu'à ce que
quelqu'un clique « Accepter » (le fichier part en file comme d'habitude) ou « Refuser ».

| Route | Clé | Réponse |
| --- | --- | --- |
| `POST /api/v1/requests` corps `{"source": "sonarr", "arrId": 1234}` | écriture | **202** demande créée (`status: "pending"`), **200** si ce fichier a déjà une demande en attente, **404** fichier inconnu de Sonarr/Radarr ou du hub, **409** déjà en HEVC, déjà en file ou série marquée « ne jamais réencoder », **403** avec la clé lecture |
| `GET /api/v1/requests?status=pending\|accepted\|rejected` | lecture ou écriture | Les 200 dernières demandes |
| `GET /api/v1/requests/{id}` | lecture ou écriture | Une demande : `id`, `source`, `arrId`, `title`, `path`, `status`, `note`, `createdAt`, `decidedAt`, `job` (`id`, `status`, `progress` une fois acceptée) |

`arrId` est l'`episodeFileId` (Sonarr) ou le `movieId` (Radarr) du fichier **actuel**. La clé écriture n'est acceptée
que sur `POST /api/v1/requests` et sur les deux annonces ci-dessous ; elle ne donne accès à aucun réglage ni à aucune autre action. Une session web ne peut pas
créer de demande (protection contre une page piégée) ; la clé écriture permet aussi de lire les routes `GET /api/v1/*`.

```bash
WKEY=la-cle-ecriture
curl -s -X POST -H "X-Api-Key: $WKEY" -H "Content-Type: application/json" \
  -d '{"source": "radarr", "arrId": 31}' http://IP-DU-SERVEUR:8095/api/v1/requests
curl -s -H "X-Api-Key: $KEY" http://IP-DU-SERVEUR:8095/api/v1/requests/1      # pending, accepted ou rejected
```

### Remplacer un fichier abîmé (Leanarr)

Le hub repère les fichiers abîmés, tient la liste et contrôle le nouveau fichier. L'outil tiers choisit la version et la
remplace. Le hub ne l'appelle jamais : c'est l'outil qui lit la liste, toutes les quelques minutes.

| Route | Clé | Réponse |
| --- | --- | --- |
| `GET /api/v1/damaged` | lecture ou écriture | Fichiers à traiter (`open`, `replacing`, `checking`). `?status=all` : tout l'historique, `?status=<état>` : un seul état |
| `GET /api/v1/damaged/{id}` | lecture ou écriture | Un seul fichier, pour suivre le contrôle |
| `POST /api/v1/damaged/{id}/replacing` | écriture | « Je m'en occupe » : plus de réencodage de cet épisode ou de ce film pendant 48 h. À rappeler pour prolonger. **409** pendant un encodage, ou si la ligne est déjà traitée |
| `POST /api/v1/damaged/{id}/replaced` | écriture | « C'est remplacé », une fois le nouveau fichier en place : **202**, le contrôle suit. Corps facultatif : `arrId` (nouvel `episodeFileId`, ou `movieId`) ou `fileName`, utiles si plusieurs fichiers correspondent |

```json
{
  "id": 12, "source": "sonarr", "arrId": 501, "type": "episode", "title": "Lost",
  "path": "/series/Lost/Season 01/Lost - S01E01.mkv", "arrPath": "/tv/Lost/Season 01/Lost - S01E01.mkv",
  "size": 2147483648, "defect": "holes", "missingPercent": 36.0,
  "detail": "environ 36 % du contenu manque (morceaux vides dans le fichier)",
  "status": "open", "foundAt": "2026-12-28T04:10:00Z", "updatedAt": "2026-12-28T04:10:00Z", "holdUntil": null,
  "badFiles": [{"name": "Lost - S01E01.mkv", "size": 2147483648}], "lastCheck": null
}
```

- `defect` : `holes` (morceaux vides, `missingPercent` donne la part manquante) ou `damaged` (autre défaut, voir `detail`).
- `status` : `open` (à remplacer), `replacing`, `checking`, `healthy` (nouveau fichier sain), `ignored` (écarté à la main),
  `closed` (fichier changé ou retiré sans annonce).
- `lastCheck.result` après une annonce : `healthy`, `damaged` (la ligne redevient `open`, choisir une autre version),
  `missing` (nouveau fichier introuvable) ou `error` (contrôle impossible) ; dans ces deux cas, refaire l'annonce.
  `lastCheck.warnings` signale une langue perdue, sans refuser le fichier.
- Le contrôle cherche les morceaux vides, vérifie que le fichier s'ouvre et qu'il dure au moins 90 % de l'ancien. Il ne
  relit pas tout le fichier : un défaut plus fin, ou moins de 2 à 3 % de vide, peut lui échapper.
- `badFiles` : toutes les versions abîmées déjà vues, à ne pas remettre en place.

### Réparer un titre signalé

Un membre signale un problème (langue absente, mauvais fichier) : un outil tiers cherche un meilleur fichier. Le hub ne
télécharge et ne remplace rien. Il dit ce qu'il sait du fichier, ne le réencode pas pendant la réparation, puis accepte
ou refuse le remplaçant.

| Route | Clé | Réponse |
| --- | --- | --- |
| `GET /api/v1/files/{source}/{arrId}` | lecture ou écriture | Fiche d'un fichier, réencodé ou non : pistes, langues, défauts, blocage. `source` : `sonarr` (`episodeFileId`) ou `radarr` (`movieId`) |
| `POST /api/v1/holds` | écriture | Bloque le réencodage 48 h. **201**, ou **200** avec le blocage déjà en cours. **409** pendant un encodage |
| `GET /api/v1/holds` | lecture ou écriture | Blocages en cours. `?status=all` ou `?status=<état>` |
| `GET /api/v1/holds/{id}` | lecture ou écriture | Un blocage, pour suivre le contrôle |
| `POST /api/v1/holds/{id}/renew` | écriture | Prolonge de 48 h, 14 jours au plus depuis le début. Le corps peut changer les langues exigées |
| `POST /api/v1/holds/{id}/replaced` | écriture | Remplaçant en place : **202**, le contrôle suit. Corps facultatif : `arrId` (nouvel identifiant) ou `fileName` |
| `POST /api/v1/holds/{id}/release` | écriture | Libère sans contrôle. Corps facultatif : `outcome`, `repaired` ou `abandoned` |

```json
{"source": "sonarr", "arrId": 501, "reason": "français absent", "reportId": "42",
 "accept": [{"audio": ["jpn", "fre"]}, {"audio": ["jpn"], "subtitles": ["fre"]}]}
```

- `accept` : combinaisons de langues acceptées, une seule suffit (ici, japonais et français, ou japonais sous-titré
  français). Pour une seule combinaison, `requiredAudio` et `requiredSubtitles` suffisent. Sans langue exigée, une langue
  perdue donne seulement un avertissement.
- `status` : `active`, `checking`, `healthy` (remplaçant accepté, blocage levé), `released`, `expired` (48 h sans nouvelles).
- `lastCheck.result` : `healthy`, `damaged`, `missing_language` (refusés : le blocage reste, `refusals` compte les refus),
  `missing` (fichier introuvable) ou `error` (refaire l'annonce). L'outil garde l'ancien fichier jusqu'à `healthy`.
- Le contrôle lit l'étiquette des pistes, pas la voix. Une piste sans étiquette est comptée à part
  (`unlabelledAudio`, `unlabelledSubtitles`) : elle peut contenir la langue cherchée.
- Un fichier qui attendait dans la file en est retiré, puis y retourne à la fin du blocage, sauf s'il est en HEVC.
- Fiche d'un fichier : `reencoded.tracksBefore` donne les pistes de l'original (réencodages faits depuis le hub 1.52.0),
  `seeding` dit s'il est encore partagé par un torrent, `tracks` vaut `null` si le fichier n'a pas pu être relu.

Les erreurs répondent `{"detail": "..."}` avec le code HTTP : 401 (clé absente ou fausse), 403 (clé lecture sur une
route d'écriture), 400 (paramètre invalide), 404, 409.

Le hub continue de poser l'étiquette `reencodearr` et les profils « … - Reencodage protege » dans Sonarr et Radarr
(voir le [guide](docs/GUIDE.md)) : un outil comme Leanarr peut s'en servir pour protéger ces titres sans appeler l'API.

## Prérequis

- **Docker** sur la machine du hub, avec accès en écriture aux dossiers des séries et des films.
- **Au moins un GPU** sur une machine agent, Linux ou Windows : une carte NVIDIA (pilote installé) ou un GPU Intel
  intégré/Arc de 7e génération ou plus (Quick Sync, idéal pour des portables de bureau ; sous Linux, paquets
  `intel-media-va-driver` et `libmfx-gen1.2`), ou un GPU AMD (VAAPI sous Linux avec `mesa-va-drivers`, AMF sous
  Windows). Sans GPU, l'encodage logiciel (CPU) est possible mais très lent.
- **Sonarr et/ou Radarr** (facultatifs) : leur URL et leur **clé API** (Settings → General → Security) servent aux
  affiches et à relancer la recherche des fichiers défectueux.
- **Clé API TMDB** (facultative, gratuite sur themoviedb.org) ou **OMDb** : affiches des séries et films absents de
  Sonarr et Radarr.
- Les agents doivent pouvoir joindre le hub à l'adresse `PUBLIC_URL` (port 8095 par défaut).

## Contributeurs

- [romain350](https://github.com/romain350) : auteur de Reencodearr (hub, agents, interface).
- [MrMoustaki57](https://github.com/MrMoustaki57) : déploiement et tests en conditions réelles (VM GPU, portables
  de bureau, migration depuis TrueNAS), retours de terrain et idées à l'origine de nombreuses améliorations
  (Quick Sync, conditions de travail des portables, onglet Échecs, déménagement du hub).
- Claude (Anthropic), assistant de code : revue du projet, corrections, GPU Intel et AMD, onglet Échecs, conditions de
  travail, lecture directe, renouvellement des jetons, tests automatisés.

## Licence

MIT, voir [LICENSE](LICENSE).
