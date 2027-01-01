# Reencodearr : guide détaillé

Conteneur Docker qui encode une bibliothèque de séries et de films en HEVC (H.265) avec les GPU de plusieurs machines.

- Tuiles avec affiche, taille, nombre d'épisodes, nombre déjà en HEVC, état `5/70` avec roue de chargement.
- Sélection de plusieurs séries, puis : scanner, encoder, annuler, supprimer les mauvais épisodes et relancer Sonarr.
- Onglet **Films** sur le même principe, une tuile par film (taille, codec, définition, durée), avec Radarr
  pour les affiches, la relance de recherche après suppression et l'arrêt du suivi une fois le film encodé.
- Hosts ajoutés par une seule commande ; choix des GPU utilisés par host.
- File d'attente avec réservation atomique : un épisode n'est jamais encodé deux fois, sur deux machines ou non.
  Chaque réservation a son jeton et son dossier de travail : si un job est repris par un autre GPU, l'ancien worker
  est arrêté et ne peut plus agir dessus.
- Dans la file : « Prioriser » passe un fichier en tête ; « Forcer » le lance tout de suite (si aucun GPU n'est libre, l'encodage le moins avancé est interrompu et remis en file juste derrière, sans tentative perdue).
- Sélection de séries ou de films : les actions (scanner, encoder, annuler, arrêter le suivi, supprimer les défectueux)
  apparaissent dans une barre en bas de l'écran.
- Onglet **Statistiques** : espace gagné, courbe cumulée, plus gros gains, estimation de ce qui reste à gagner.
- Interface en thème clair ou sombre (suit le système), utilisable sur téléphone.
- Assistant de premier lancement (compte admin, Sonarr, Radarr, TMDB/OMDb, adresse du hub), page de connexion,
  onglet Paramètres (qualité, remplacement, renommage, scan, Sonarr, Radarr, affiches, réseau et bail des agents).

## Installation

```bash
cp .env.example .env      # puis adapter les chemins, PUBLIC_URL, PUID/PGID
docker compose up -d      # docker build -t ghcr.io/romain350/reencodearr:latest . pour construire en local
```

Au premier accès à `http://HUB:8095`, un **assistant** crée le compte administrateur puis propose de configurer
Sonarr, Radarr, les clés TMDB/OMDb et l'adresse du hub (chaque connexion peut être testée, chaque étape sauf le compte
peut être passée). Tout est enregistré dans `/data/hub.db` : l'assistant ne revient plus aux démarrages suivants, et
se relance au besoin depuis **Paramètres → Assistant de configuration**. Ouvrez l'interface juste après le premier
démarrage : tant que le compte n'est pas créé, n'importe qui joignant le port peut le créer.

**Sauvegarde de la configuration** : Paramètres → *Sauvegarde de la configuration* exporte les réglages dans un
fichier JSON, par catégorie (qualité, remplacement, scan, Sonarr, Radarr, affiches, réseau, avancé). Les clés API
(Sonarr, Radarr, TMDB, OMDb) ne sont incluses que si la case est cochée ; sans elles, l'import garde les clés déjà
enregistrées. Le fichier se réimporte au même endroit ou dès la deuxième étape de l'assistant d'une nouvelle
installation (« Restaurer »). Les comptes, les hosts et l'historique ne sont pas exportés.

Compatibilité : si `ADMIN_PASSWORD` est fourni, le compte `ADMIN_USER` est créé au démarrage comme avant, et
l'assistant s'affiche après la connexion pour le reste de la configuration. Une installation existante (compte déjà
en base) ne voit pas l'assistant.

- `/series` : un sous-dossier = une série. Le conteneur doit pouvoir y **écrire** (`PUID`/`PGID`).
- `/movies` (facultatif) : un sous-dossier = un film, comme les range Radarr (`Titre (2013)/Titre (2013).mkv`) ; un
  fichier vidéo posé directement à la racine compte aussi pour un film. Même droits d'écriture que `/series`. Sans ce
  volume, l'onglet Films l'indique et reste vide. Dans un dossier de film, le plus gros fichier donne codec,
  définition et durée de la tuile ; les autres vidéos (bonus) sont encodées aussi.
- `/data` : base, affiches, fichiers encodés en transit. Prévoir de la place (2 à 5 Go par encodage en cours).
- `PUBLIC_URL` : adresse que les **agents** utilisent pour joindre le hub.
- Un seul processus (`--workers 1`) : ne pas en lancer plusieurs.

## Ajouter un host

Onglet **Hosts → Ajouter un host**, puis coller la commande affichée sur la machine Linux (root, `python3`, `curl`, pilote NVIDIA) :

```bash
curl -fsSL 'http://HUB:8095/enroll/<code à usage unique>' | sudo bash
```

Elle installe `/opt/reencodearr-agent` et un service systemd. Si `ffmpeg` n'a pas NVENC, une version statique est téléchargée
(variable `AGENT_FFMPEG_URL` du hub pour changer la source). L'agent n'ouvre aucun port : il appelle le hub.
Les GPU détectés apparaissent dans l'onglet Hosts ; cochez ceux à utiliser. Le « CPU » (libx265) est décoché par défaut.

**Host Windows** (Windows 10/11, Windows Server 2016 et plus, GPU NVIDIA avec son pilote) : dans la même fenêtre,
choisir « Windows », puis coller la commande dans un PowerShell ouvert en administrateur :

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm 'http://HUB:8095/enroll/<code>/windows' | iex"
```

Elle installe dans `C:\ProgramData\Reencodearr-agent` un Python embarqué (sans installation), ffmpeg avec NVENC
(`AGENT_FFMPEG_URL_WINDOWS`, `AGENT_PYTHON_URL_WINDOWS` pour changer les sources) et l'agent, puis une tâche planifiée
« Reencodearr agent » (compte SYSTEM, au démarrage) qui le fait tourner. Journal : `agent.log` dans ce dossier.

**Machine non persistante** (VM ou serveur remis à zéro à chaque démarrage) : choisir « Windows non persistant ». La
commande est alors réutilisable : la tâche planifiée la relit sur le hub à chaque démarrage, réinstalle ce qui manque et
réenregistre la machine sous le **même host** (nom, GPU cochés gardés, nouveau jeton). Les encodages que la machine avait
avant de redémarrer repartent en file sans tentative perdue. Lancez la commande une fois avant de figer l'image ; si
l'image ne garde pas la tâche planifiée, mettez la commande dans son script de démarrage. Une commande = une machine.
Elle doit servir une première fois dans les 7 jours, puis reste valable jusqu'à « Retirer ce host », qui la révoque.

**Mettre à jour un agent** : quand un host tourne avec un agent plus ancien que celui du hub, l'onglet Hosts affiche
« Mettre à jour l'agent (1.3.0 → 1.4.0) ». Un clic suffit : le host ne prend plus de nouveau fichier, ses
téléchargements et encodages en cours repartent en file (sans tentative perdue), un envoi déjà commencé va à son
terme, puis l'agent télécharge la nouvelle version depuis le hub et redémarre. Les agents antérieurs à 1.4.0 ne savent
pas le faire seuls : le hub les arrête, et en conteneur Docker les relance avec la nouvelle version. Installé comme
service systemd, un tel agent repart dans son ancienne version : l'onglet affiche alors la commande à lancer une fois
sur la machine, les mises à jour suivantes passent par le bouton.

**GPU Intel (Quick Sync, agent 1.6.0 et plus)** : un GPU Intel intégré ou Arc apparaît dans l'onglet Hosts comme
« GPU Intel ». Il est coché d'office sur un nouveau host, à cocher à la main sur un host existant. Sous Windows, le
pilote graphique Intel suffit ; sous Linux, installez `intel-media-va-driver` et `libmfx-gen1.2`, et en Docker passez
`/dev/dri` au conteneur (voir `docker-compose.agent.yml`). La qualité se règle à part (Paramètres → Encodage → Réglages avancés, Intel,
25 par défaut, même échelle que le CQ de NVENC). Un portable encode nettement moins vite qu'une carte NVIDIA de bureau :
branchez-le en Ethernet, le transfert des fichiers devient sinon plus long que l'encodage.

**GPU AMD (agent 1.9.0 et plus)** : sous Linux, un GPU AMD apparaît comme « GPU VAAPI » (encodeur `hevc_vaapi`). Il faut
`/dev/dri/renderD128` et le pilote VA-API de Mesa (`sudo apt install mesa-va-drivers`, déjà présent dans l'image Docker
de l'agent, avec `/dev/dri` passé au conteneur). Une autre carte se choisit avec la variable `VAAPI_DEVICE`. Un GPU
Intel passe par Quick Sync quand il le peut, et par VAAPI sinon. Sous Windows, un GPU AMD apparaît comme « GPU AMD »
(encodeur `hevc_amf`, pilote AMD à jour). La qualité se règle dans Paramètres → Encodage → Réglages avancés, « AMD et VAAPI » (24 par
défaut, plus bas = meilleure qualité).

**Pilote NVIDIA et version de ffmpeg** : le ffmpeg 8.x téléchargé par défaut (BtbN) exige le pilote NVIDIA **570 ou
plus**. Avec un pilote plus ancien (par exemple le 550 des paquets Debian 13), NVENC ne marche pas et l'onglet Hosts
l'indique. Deux solutions : mettre le pilote à jour, ou utiliser jellyfin-ffmpeg 7, qui accepte ces pilotes et les GPU
Pascal (GTX 10xx). En service systemd, installez le paquet `jellyfin-ffmpeg7` (dépôt
[repo.jellyfin.org](https://jellyfin.org/docs/general/installation/linux)) puis relancez la commande d'installation :
elle le choisit d'elle-même. En Docker, prenez l'image `reencodearr-agent:latest-ffmpeg7`.

**Docker et nvidia-uvm (pilote NVIDIA des paquets Debian)** : `/dev/nvidia-uvm` n'est pas créé au démarrage et le
NVIDIA Container Toolkit ne le transmet pas, ce qui empêche CUDA (décodage GPU) de démarrer dans le conteneur. Sur l'hôte,
installez `nvidia-modprobe` et ajoutez un service qui crée ces fichiers au démarrage :

```ini
# /etc/systemd/system/nvidia-uvm-init.service  (puis : systemctl enable --now nvidia-uvm-init)
[Unit]
Description=Cree /dev/nvidia-uvm pour les conteneurs
Before=docker.service

[Service]
Type=oneshot
ExecStart=/usr/bin/nvidia-modprobe -u -c=0
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
```

Puis décommentez les lignes `/dev/nvidia-uvm` et `/dev/nvidia-uvm-tools` de `devices` dans `docker-compose.agent.yml`.

Fonctionnement d'un encodage : l'agent télécharge la source, encode (NVENC ou Quick Sync, avec repli en décodage logiciel si le
décodage GPU échoue), décode le résultat pour vérifier, l'envoie au hub. Le hub contrôle (durée, pistes, langues,
codec, gain), copie sous un nom caché `.xxx.part`, renomme, puis traite l'original (suppression ou quarantaine).
Si un agent disparaît, son bail expire et l'épisode repart en file.

## Épisodes et films défectueux

Le **scan rapide** relit chaque fichier sans décoder : zones à zéro, conteneur Matroska cassé, contenu manquant, absence
de piste vidéo. Un épisode marqué défectueux n'est pas mis en file (sauf case « Réessayer »). **Confier les
défectueux à Leanarr** les ajoute à la liste que Leanarr consulte : il choisit une autre version et la remplace, puis le
hub contrôle le nouveau fichier. Le hub ne retire rien et ne lance aucune recherche. Chaque bibliothèque a sa propre `.quarantaine/`, vidée à la
main dans Paramètres.

## Conditions de travail (PC de bureau, portables)

Bouton **Conditions de travail** d'un host (agent 1.8.0 ou plus récent) : le host ne prend un fichier que si toutes
les conditions cochées sont remplies.

- **Sur secteur** : rien sur batterie. Une machine sans batterie compte comme sur secteur.
- **PC verrouillé ou inutilisé** : personne de connecté, session verrouillée, ou aucune activité depuis N minutes.
  Sous Windows, l'agent (compte SYSTEM) lit l'état des sessions (WTS) ; sous Linux, `loginctl`. Les connexions à
  distance (SSH) ne comptent pas.
- **Plage horaire**, par exemple `18:00-08:00` (heure de la machine), avec ou sans le week-end entier.
- **Température maximale** : GPU NVIDIA (`nvidia-smi`) et sondes du processeur (`/sys/class/thermal`, WMI sous
  Windows). L'encodage suivant attend que la machine soit redescendue 5 °C sous la limite.
- **Priorité basse** : ffmpeg tourne en priorité « inférieure à la normale », le PC reste fluide.

Par défaut, quand une condition tombe pendant un encodage (portable débranché, utilisateur de retour), l'agent rend le
fichier au hub : il repart en file **sans tentative perdue**. Décochez « Rendre le fichier en cours » pour laisser
l'encodage finir. La température n'interrompt jamais un encodage. La carte du host affiche « En attente : … » et
signale une condition que la machine ne sait pas détecter (elle est alors ignorée).

## Icône de l'agent sous Windows

L'agent 1.13.0 ou plus récent installe une petite icône dans la zone de notification (près de l'horloge), pour chaque
utilisateur qui ouvre une session, et un raccourci **Reencodearr** dans le menu Démarrer qui ouvre sa fenêtre. Depuis
l'agent 1.14.0, elle reprend les couleurs du hub (thème sombre, accent rouge) :
- l'icône est le logo Reencodearr entouré d'un anneau : l'anneau se remplit avec la progression du fichier en cours ;
  sa couleur donne l'état (vert : au travail ; orange : en attente ou en pause, la raison s'affiche au survol ; gris :
  rien à faire ; rouge : désactivé ou agent arrêté) ;
- la fenêtre montre chaque fichier en cours (téléchargement, encodage, contrôle, envoi) avec sa barre de progression,
  puis l'historique de ce PC : 200 derniers fichiers, résultat (encodé, échec, rendu parce que le PC était utilisé,
  ignoré) et gain ;
- **Mettre en pause / Reprendre** (bouton de la fenêtre ou menu clic droit) : la pause ne concerne que ce PC. Le
  fichier en cours est rendu au hub, qui le confie à un autre host, et aucun nouveau fichier n'est pris jusqu'à la
  reprise. La pause survit au redémarrage du PC ; le hub affiche « en pause sur ce PC » sur la carte du host ;
- **Réglages…** : travailler seulement quand le PC n'est pas utilisé (et après combien de minutes sans clavier ni
  souris), et encoder en priorité basse. Ces réglages sont enregistrés dans le hub, comme s'ils avaient été changés
  dans **Réglages du host** ; les autres conditions (plages horaires, secteur, température) restent gérées dans le hub ;
- menu clic droit : état, pause, fenêtre, réglages, hub, journal de l'agent, masquer l'icône jusqu'à la prochaine
  session.

L'agent écrit `status.json` et `history.json` dans son dossier (`C:\ProgramData\Reencodearr-agent`) et l'icône
(`tray.ps1`, PowerShell) les lit. L'icône tourne avec les droits de l'utilisateur : pour une pause ou un réglage,
elle dépose un petit fichier dans le sous-dossier `control`, le seul où les utilisateurs du PC peuvent écrire ; l'agent
le lit dans les 2 secondes, l'efface et l'applique. L'icône elle-même n'envoie rien sur le réseau. Elle apparaît à la
mise à jour de l'agent, ou au plus tard à la prochaine ouverture de session.

### Carte NVIDIA qui disparaît

Si le pilote NVIDIA plante, `nvidia-smi` ne voit plus la carte et l'agent ne propose plus que le processeur. L'onglet
Hosts en donne la raison (carte en erreur dans le Gestionnaire de périphériques, carte absente...). Sous Windows,
l'agent relance lui-même un pilote planté (comme `pnputil /restart-device`), au plus une fois par heure et jamais
pendant un encodage NVIDIA. Dès que la carte répond de nouveau, NVENC est retesté et le travail reprend tout seul.
Si rien n'y fait, redémarrez le PC.

## Lecture directe des médias

Par défaut, l'agent télécharge chaque source depuis le hub, qui la lit sur le NAS : le fichier traverse le réseau
deux fois. Si la machine de l'agent voit elle-même le partage des médias, renseignez dans **Réglages du host** le
dossier qui correspond, sur cette machine, à la racine des séries et à celle des films du hub (par exemple
`\\nas\series` sous Windows, `/mnt/series` sous Linux ; en conteneur, montez le partage en lecture seule). L'agent
1.10.0 ou plus récent lit alors la source directement. Le résultat est toujours envoyé au hub, qui le vérifie et
remplace l'original.

Si le fichier est introuvable sur le partage ou n'a pas la taille attendue, l'agent le télécharge comme avant ; la
carte du host compte les fichiers lus en direct et donne la raison du dernier repli. Sous Windows, l'agent tourne en
compte SYSTEM, qui accède au réseau avec le compte de la machine : le partage doit l'accepter (ou l'accès invité),
sinon l'agent se rabat sur le téléchargement.

## Hosts à distance (amis, famille)

Un PC hors de chez vous peut encoder aussi : son agent télécharge la source depuis le hub, l'encode, puis renvoie le
résultat, le tout en HTTPS sortant (rien à ouvrir chez l'ami). Il faut une adresse publique pour le hub, **séparée** de
l'adresse locale, pour que les agents de la maison ne passent pas par Internet.

1. **Relais HTTPS** (VPS relié à la maison, reverse proxy) qui n'expose que les routes des agents :
   `/api/agent/` (travail), `/enroll/` (installation, code à usage unique) et `/agent/agent.py` (mises à jour,
   l'agent n'utilise rien d'autre). L'interface et `/api/` restent fermées. Exemple Caddy :

   ```
   reencodearr.exemple.fr {
       @agents path /api/agent/* /enroll/* /agent/agent.py
       handle @agents {
           reverse_proxy 10.0.0.2:8095 {      # adresse du hub vue depuis le relais (WireGuard...)
               flush_interval -1
               transport http {
                   read_timeout 15m
                   write_timeout 15m
               }
           }
       }
       respond 404
   }
   ```

   Avec Nginx : un `location ~ ^/(api/agent/|enroll/|agent/agent\.py$)` qui fait le `proxy_pass`, avec
   `client_max_body_size 300m;`, `proxy_request_buffering off;`, `proxy_buffering off;` et
   `proxy_read_timeout 900s;`, et `return 404` partout ailleurs. Un relais Cloudflare gratuit (limite de 100 Mo
   par requête) convient aussi pour l'envoi, puisque les résultats partent en morceaux de 64 Mo.
2. Paramètres → **Adresse pour les hosts à distance** : `https://reencodearr.exemple.fr`. Laissez « URL publique du
   hub » sur l'adresse locale.
3. Hosts → **Ajouter un host**, cochez « Machine à distance » : la commande utilise l'adresse du relais. Le host est
   marqué « à distance » ; il reçoit toujours l'adresse du relais, et les hosts de la maison toujours l'adresse
   locale. La case existe aussi dans **Réglages du host** pour un host déjà installé.
4. **Réglages du host** : fixez une **taille maximale** de fichier (par exemple 8 Go) et, si besoin, une
   **définition maximale** (1080p = pas de 4K) ; les fichiers plus gros restent aux autres hosts.

Transferts (hub 1.23.0, agent 1.12.0 ou plus) : une coupure pendant le téléchargement de la source reprend où elle
s'était arrêtée (requête Range) ; le résultat part en morceaux de 64 Mo, et après une coupure l'agent demande au hub
ce qu'il a reçu et repart de là. Jusqu'à 8 coupures d'affilée sont tolérées (attente de 5 s à 1 min entre deux
essais). Si la connexion reste coupée plus longtemps que le bail (300 s par défaut, Paramètres), le fichier repart en
file pour un autre host.

À savoir : chaque fichier fait l'aller et le retour par votre connexion (débit montant), et une copie temporaire de
vos fichiers passe sur le PC de l'ami, effacée après l'envoi. Un host se coupe ou se retire depuis l'onglet Hosts,
et « Renouveler le jeton » invalide son ancien jeton.

### Transferts pendant l'encodage (hosts à distance)

Sur un host à distance (case « Machine à distance »), ou quand la source met plus d'une minute à arriver, l'agent
télécharge le fichier suivant et envoie le précédent pendant qu'il encode : le GPU n'attend plus le réseau. Il garde au plus trois fichiers
par GPU (un à l'encodage, le suivant prêt, le précédent en cours d'envoi) et vérifie d'abord la place sur le disque.
En pause, ou si le host est désactivé, le fichier téléchargé d'avance retourne au hub sans compter comme un échec.
Sur le réseau local, rien ne change : un fichier à la fois. Dans ce mode, le contrôle du résultat (décodage
complet) se fait aussi pendant l'encodage suivant, juste avant l'envoi : le GPU enchaîne sans temps mort.

Pour un host à distance (ou après un téléchargement lent), une source de plus de 256 Mo arrive en 4 morceaux
simultanés : sur un long trajet, chaque connexion plafonne, et 4 connexions vont jusqu'à 2 fois plus vite.

### Débit vers les hosts à distance et priorité à Jellyfin

Les sources partent vers les hosts à distance par la ligne montante de la maison, celle qui sert aussi Jellyfin aux
spectateurs extérieurs. Dans Paramètres → Machines et réseau, carte « Débit vers les hosts à
distance » (les serveurs Jellyfin sont dans la rubrique Jellyfin) :

- **Débit maximal** (25 Mo/s par défaut, 0 = sans limite) : total partagé entre tous les hosts à distance. Les hosts
  du réseau local et les résultats qui reviennent (ligne descendante) ne sont jamais limités.
- **Pendant une lecture Jellyfin depuis l'extérieur** : le hub interroge Jellyfin toutes les 20 s (jusqu'à deux
  serveurs, avec une clé API) et réduit le débit à ce pourcentage (40 % par défaut) tant que quelqu'un regarde depuis
  une adresse publique ou Tailscale (100.64.0.0/10 : un ami par Tailscale passe aussi par la box). Les lectures depuis
  une adresse privée (maison, réseaux Docker) ou en pause ne comptent pas.
- **Adresses du relais** : si un serveur Jellyfin voit ses spectateurs extérieurs sous l'adresse privée d'un relais
  (Caddy, socat, WireGuard...), indiquez-la ici pour qu'elle compte comme extérieure.

Le Journal (source « transfer ») note quand le débit est réduit puis rétabli. Un host à distance reçoit en priorité,
parmi les 20 premiers fichiers de la file, celui qui fait gagner le plus de place par Mo transféré (source au débit
élevé pour sa définition, H.264 plutôt que HEVC) ; un fichier passé en tête part toujours en premier.

- **Heures creuses** : de `night_from` à `night_to` h (heure de Paris, plage à cheval sur minuit acceptée), le
  plafond devient `night_mbs` Mo/s (35 par défaut, de 1 h à 7 h). La réduction pendant une lecture Jellyfin
  extérieure s'applique aussi la nuit. 0 = même plafond que le jour.

### Fichier regardé dans Jellyfin

Avant de remplacer un fichier, le hub demande aux serveurs Jellyfin réglés si quelqu'un le regarde (pause comprise),
d'où qu'il le regarde. Le fichier est reconnu par son nom, ou par série + SxxEyy, ou par titre pour un film. Si oui,
le fichier vérifié reste dans le dossier de transit, la file indique « regardé dans Jellyfin » et le hub réessaie
toutes les 2 min ; il remplace à la fin de la lecture. Une session restée ouverte plus de 6 h n'empêche plus le
remplacement, et un Jellyfin qui ne répond pas ne bloque rien.

### Prévenir Jellyfin après un remplacement

Après chaque remplacement, le hub appelle `POST /Library/Media/Updated` sur chaque serveur Jellyfin réglé : Jellyfin
relit ce seul fichier, sans scan complet. Un fichier renommé est envoyé en « Deleted » (ancien chemin) et « Created »
(nouveau chemin) dans le même appel ; sinon « Modified ». Il faut, par serveur :

- une clé API dédiée nommée « Reencodearr » (Jellyfin → Tableau de bord → Clés API), distincte de la clé de lecture
  des sessions, à coller dans « Clé « Reencodearr » » ; sans elle, ce serveur n'est pas prévenu ;
- la correspondance des dossiers, « dossier du hub=dossier vu par Jellyfin », séparés par des virgules. Exemple :
  `/movies=/movies, /series=/tvshows` pour l'un, `/movies=/media/films, /series=/media/series` pour l'autre.

L'appel part en arrière-plan : un Jellyfin éteint ou lent ne retarde jamais le remplacement, l'échec est noté au
Journal (source « jellyfin »). Les boutons « Tester la clé » envoient une liste vide, qui ne fait rien relire.

## 4K HDR, Dolby Vision et AV1

L'agent 1.12.0 garde le HDR des sources 10 bits, quel que soit le GPU :
- encodage en **HEVC Main 10** (10 bits) ;
- colorimétrie recopiée (BT.2020, transfert PQ pour le HDR10 ou HLG) ;
- avec l'encodeur CPU (libx265), métadonnées HDR10 statiques (master-display, MaxCLL) recopiées. Les encodeurs
  GPU les reprennent selon la version de ffmpeg : vérifiez sur un fichier avant de lancer une série.

Le hub refuse un résultat qui aurait perdu le HDR ou serait repassé en 8 bits (l'original est gardé, le fichier
apparaît dans l'onglet Échecs). La couche **Dolby Vision** n'est pas gardée : un fichier Dolby Vision avec image de
repli HDR10 (profils 7, 8.1) devient du HDR10 ; un fichier **sans repli** (profil 5) est ignoré, car ses couleurs
seraient fausses sur tous les lecteurs.

**AV1 → HEVC** : par défaut l'AV1 est laissé tel quel (il est déjà compact). Pour les lecteurs ou les GPU qui ne
décodent pas l'AV1, cochez « Réencoder aussi les sources AV1 en HEVC » dans Paramètres → Encodage : le résultat peut grossir jusqu'à la
limite réglée (+50 % par défaut), sinon l'original est gardé. Le décodage AV1 matériel demande une NVIDIA RTX 30 ou
plus récente, une Intel de 11e génération ou plus, ou une AMD RX 6000 ; les autres décodent l'AV1 par le processeur,
ce qui est très lent en 4K. Commencez par un épisode pour vérifier le résultat sur vos lecteurs.

## Temps restant, statistiques par machine, alerte de quarantaine

- **File d'attente** : fin estimée de la file au rythme des 6 dernières heures (tous hosts confondus), et temps restant
  de chaque encodage en cours.
- **Statistiques** : par machine, fichiers et gain total, ceux des 7 derniers jours, et débit pendant l'encodage (Go
  de source par heure, pour comparer un GPU et un portable) ; temps estimé pour encoder le reste de la bibliothèque.
- **Alerte de quarantaine** : au-delà du seuil réglé dans Paramètres (200 Go par défaut, 0 = jamais), un bandeau
  s'affiche en haut de l'interface et une ligne est écrite au journal. La taille est mesurée toutes les 10 minutes.

### Place à gagner par série et par film

Chaque tuile des onglets Séries et Films affiche « ≈ X à gagner » : la place que le réencodage de ses fichiers pas
encore en HEVC devrait libérer. L'estimation part du rapport mesuré sur les fichiers déjà réencodés, réduit pour une
source déjà peu gourmande pour sa définition (1080p sous 4,5 Mbit/s, par exemple) ; les fichiers déjà en HEVC et les
codecs gardés tels quels comptent pour 0. Le tri « Place à gagner » (en Go ou en % du poids) met en tête ce qui
rapporte le plus, et le détail d'une série donne le chiffre fichier par fichier. C'est une indication pour choisir :
rien n'est jamais mis en file d'après ce chiffre, c'est toujours vous qui décidez.
### Doublons

Le bouton « Doublons » des onglets Séries et Films liste les fichiers en double probable : le même épisode présent
plusieurs fois (y compris dans un autre dossier de la même série, ou dans un épisode double S01E03E04), le même film
en plusieurs fichiers ou dossiers (titre et année ; un dossier sans année est rapproché de chaque année), et les
fichiers de même taille et même durée. Les bonus de moins de 40 min et deux films de même titre mais d'années
différentes ne sont pas rapprochés. Les groupes sont triés par place occupée par les copies les moins grosses. C'est
une liste seulement : le hub ne supprime ni ne déplace rien, vous décidez. Un groupe peut être un faux doublon
(version longue, épisode double) : chacun indique pourquoi il est là.

## Onglet Échecs

Un fichier qui a épuisé ses tentatives apparaît dans l'onglet **Échecs** (le compteur orange en donne le nombre). Les
échecs y sont regroupés par cause, déduite du message d'erreur : GPU ou pilote, espace disque, source absente ou
modifiée, résultat refusé à la vérification, fichier déjà présent, agent ou réseau, hub, erreur ffmpeg. Chaque groupe
rappelle quoi vérifier avant de relancer.

- **Relancer** (un fichier, un groupe, ou « Tout relancer ») remet les fichiers en file et retire leur marque
  « défectueux ». Un fichier sorti de la bibliothèque ou déjà en file est ignoré.
- **Écarter** retire un échec de l'onglet sans le relancer : le fichier reste marqué défectueux dans la bibliothèque.
- Le lien **journal** ouvre le journal filtré sur ce job, avec le détail de chaque tentative.

Un fichier relancé qui échoue de nouveau revient dans l'onglet.

## Sécurité

- Mots de passe hachés (scrypt), cookie `HttpOnly` + `SameSite=Strict`, en-tête anti-CSRF, blocage après 5 échecs.
- Les agents s'authentifient par un jeton propre à chaque host ; l'enrôlement utilise un code à usage unique (1 h).
- **Renouveler le jeton** (onglet Hosts, agent 1.11.0 ou plus) : le hub prépare un nouveau jeton, l'agent le reçoit à
  son signe de vie suivant, l'enregistre dans `config.json` puis s'en sert. L'ancien jeton est refusé 10 minutes plus
  tard. Rien n'est interrompu. À faire si le `config.json` d'une machine a pu être copié (PC prêté, image disque).
- **Sessions ouvertes** (Paramètres) : adresse, navigateur, dates ; « Fermer les autres sessions » déconnecte tous les
  autres navigateurs. Changer le mot de passe ferme aussi toutes les sessions.
- **Journal** (source « auth ») : connexions, échecs, blocages, et un avertissement pour toute connexion depuis une
  adresse jamais vue.

### HTTPS (reverse proxy)

Hors du réseau local, placez le hub derrière un reverse proxy HTTPS. Exemple avec Caddy (certificat automatique) :

```
reencodearr.exemple.fr {
    reverse_proxy 192.168.1.78:8095
    request_body {
        max_size 0          # pas de limite : les agents envoient des fichiers de plusieurs Go
    }
}
```

Avec Nginx (ou Nginx Proxy Manager, onglet « Advanced ») : `client_max_body_size 0;`, `proxy_request_buffering off;`
et `proxy_read_timeout 3600s;`, sinon l'envoi des résultats échoue (413 ou coupure).

Ensuite :
- Paramètres → **URL publique du hub** : `https://reencodearr.exemple.fr` (les agents basculent seuls sur cette
  adresse, voir « Déménager le hub »). Si des agents restent sur le réseau local, gardez plutôt l'adresse locale ici
  et utilisez « Adresse pour les hosts à distance » (voir « Hosts à distance »).
- Variable `FORWARDED_ALLOW_IPS=<adresse du proxy>` dans le compose du hub : le hub lit alors la vraie adresse des
  visiteurs dans `X-Forwarded-For`. Sans elle, toutes les connexions semblent venir du proxy, et le blocage après 5
  échecs bloquerait tout le monde d'un coup.
- Le cookie de session passe en `Secure` automatiquement derrière HTTPS.

## Dossier de transit (STAGING_DIR)

Chaque fichier encodé reçu d'un agent est écrit en entier dans le dossier de transit avant vérification. Par défaut il
est dans `/data/staging`, à côté de la base : sur un NAS où `/data` est sur SSD, cela use vite les SSD (1,7 To écrits en
2 jours constatés). Réglez la variable `STAGING_DIR` vers les disques des médias, idéalement un dossier caché de la
bibliothèque, comme `/series/.reencodearr-staging` (valeur de `docker-compose.yml`). Sur le même système de fichiers que
le fichier remplacé, le résultat y est simplement renommé au lieu d'être recopié. Les dossiers cachés sont ignorés par
le scan de Reencodearr et par Jellyfin.

Le hub vérifie ce dossier chaque minute (écriture d'un petit fichier). S'il disparaît ou ne répond plus (partage réseau
figé), plus aucun fichier n'est distribué, l'en-tête de l'interface l'indique et le journal le note ; tout reprend seul
quand il revient.

### Piste audio compatible (DTS, TrueHD)

Beaucoup de TV et d'applications Jellyfin ne lisent ni le DTS (DTS-HD MA, DTS:X compris) ni le TrueHD (Atmos
compris) : Jellyfin doit alors transcoder tout le fichier. Pour chaque langue qui n'a QUE des pistes de ce type,
l'agent (1.16.0 ou plus récent) ajoute une piste E-AC3 tirée de la première d'entre elles : 5.1 au plus, 384 kbit/s
par défaut (256 en stéréo), avec la même langue et le titre « E-AC3 5.1 (compatible) ». Elle n'est jamais la piste
par défaut, et toutes les pistes d'origine restent, dans le même ordre. Une langue qui a déjà une piste AAC, AC3 ou
E-AC3 ne reçoit rien. Le hub vérifie le résultat : pistes d'origine intactes, puis exactement les pistes prévues, en
E-AC3. Réglage : Paramètres → Encodage, « Ajouter une piste audio compatible ».
La langue est lue même quand le fichier l'écrit « LANGUAGE » en majuscules (hub 1.37.1 / agent 1.16.1) : avant, ces
fichiers étaient refusés à la vérification (« langues audio differentes ») et pouvaient être relancés.

### Hub 1.49.2 / agent 1.18.7 : droits du dossier `control`

- Windows : les anciens droits du dossier `control` sont retirés avant de poser les nouveaux.

### Hub 1.49.1 / agent 1.18.6 : durcissement

- Une demande mal formée (texte invalide, listes imbriquées, date hors calendrier) reçoit une erreur 400 claire.
- Un seul envoi de résultat écrit à la fois pour un même fichier : le plus récent.
- Windows : le dossier `control` de l'agent est vérifié et ses droits sont remis en ordre à chaque démarrage.
  L'icône fonctionne comme avant.

### Hub 1.49.0 : case de réveil et raison de l'attente

- Onglet Hosts, sur un PC géré par le service de réveil : la case « Réveiller ce PC quand il y a du travail » dit si la
  file peut l'allumer. Décochée, il reste suivi (« En veille », sans alerte) ; s'il est déjà allumé, il travaille quand
  même et reste allumé jusqu'à la fin de ses fichiers.
- Un host actif qui ne reçoit rien dit pourquoi : file vide, en pause, hors des horaires des disques fragiles, pool en
  reconstruction, hors de sa plage horaire.
- Paramètres → disques : le mode « disques fragiles » est indiqué comme manuel, la surveillance du pool comme automatique.
- Le réglage « PC réveillé à la demande » du host s'appelle maintenant « PC géré par le service de réveil ».

### Hub 1.48.1 : les boutons « Copier » marchent aussi en http

- Clés d'API et commande d'installation d'un host : la copie marche quand le hub est ouvert par son adresse locale (`http://192.168.x.x`), où le navigateur bloque la méthode habituelle. La clé reste masquée.
- « Copier » ne ferme plus la fenêtre de la commande d'installation.

### Hub 1.48.0 : fichiers abîmés confiés à Leanarr

- Un seul outil choisit et remplace un fichier abîmé : Leanarr. Le hub tient la liste (`GET /api/v1/damaged`), bloque le
  réencodage pendant le remplacement (48 h, renouvelable) et contrôle le nouveau fichier. Détails :
  [README](../README.md#remplacer-un-fichier-abîmé-leanarr).
- Les fichiers troués sont cherchés dans **toute la bibliothèque**, HEVC compris, et plus seulement dans la file. Chaque
  fichier est regardé une fois, puis à chaque changement : sa place occupée sur le disque, et quelques blocs des seuls
  suspects. Rien pendant une reconstruction du pool, ni hors des horaires des disques fragiles.
- « Retélécharger » (onglet Échecs) et « Supprimer les défectueux » (bibliothèque) deviennent « Confier à Leanarr » : plus
  aucun fichier retiré, plus de recherche lancée dans Sonarr / Radarr. Le réglage « Retrait des fichiers défectueux »
  disparaît.
- L'onglet Échecs montre les fichiers suivis par Leanarr, avec un bouton « Retirer » pour une fausse alerte.

### Hub 1.47.2 / agent 1.18.5 : dossier de l'agent placé sur un autre disque

- Windows : quand `C:\ProgramData\Reencodearr-agent` est un lien (jonction) vers un autre disque, l'agent règle aussi les droits du vrai dossier.

### Hub 1.47.1 / agent 1.18.4 : contrôles et droits plus stricts

- Le corps de toutes les requêtes est borné, un nombre démesuré reçoit une erreur 400, et un résultat qui n'est pas un MKV est refusé avant d'être ouvert.
- Une machine qui se réinstalle avec sa commande réutilisable repart avec un seul jeton valable.
- La base et ses copies ne sont lisibles que par le compte du hub ; les clés n'apparaissent plus dans le journal des accès.
- Windows : seuls SYSTEM et les administrateurs peuvent écrire dans `C:\ProgramData\Reencodearr-agent` (sauf `control`, utilisé par l'icône) et lire `config.json`. L'agent règle ces droits à son démarrage.

### Hub 1.47.0 : les fichiers troués ne partent plus à l'encodage

- Certains fichiers, sans doute importés avant la fin du téléchargement, ont la bonne taille mais des morceaux entiers vides. Le hub les repère dans toute la file et les classe en « Source abîmée : environ 36 % du contenu manque », à retélécharger. Presque tous les fichiers sont écartés sans rien lire, d'après l'espace qu'ils occupent sur le disque ; pour les autres, 300 petits blocs suffisent. Ce test marche aussi en mode « disques fragiles ».
- Il est refait juste avant de remplacer l'original, même pour un fichier relancé à la main : un original troué n'est jamais effacé au profit d'un résultat troué.

### Hub 1.46.2 / agent 1.18.3 : un jeu se reconnaît à son usage de la carte

- Une application en plein écran n'est plus prise pour un jeu si elle ne fait pas travailler la carte. L'icône mesure la part du moteur 3D utilisée par ce programme : il faut 25 % ou plus dans deux des trois dernières mesures, prises toutes les 5 s. Une photo dans FastStone ou une capture d'écran ne suspend donc plus l'encodage. Une fois reconnu, le jeu le reste tant qu'il est en plein écran.
- Un jeu Steam et les programmes de la liste du host sont toujours reconnus tout de suite. Un jeu très léger peut ne pas l'être : ajoutez-le à cette liste.

### Hub 1.46.1 / agent 1.18.2 : une capture d'écran n'est plus un jeu

- L'Outil Capture d'écran de Windows couvre tout l'écran : l'agent le prenait pour un jeu et suspendait l'encodage. Il est maintenant ignoré, comme les autres outils de capture, les éléments de Windows (recherche, menu Démarrer, écran de verrouillage) et les logiciels de bureau à distance.
- Carte partagée : l'agent attend maintenant que la carte soit libre depuis 3 min (15 s avant) pour la reprendre. Entre deux retouches rapprochées de Freyja, il reprenait puis rendait la carte, et un encodage aurait recommencé du début à chaque fois.

### Hub 1.46.0 : page Paramètres rangée par rubriques

- Neuf rubriques dans un menu à gauche (au-dessus sur téléphone) : Encodage, Contrôle et remplacement, File et disques, Machines et réseau, Sonarr / Radarr / affiches, Jellyfin, Alertes et suivi, Accès et sécurité, Sauvegardes. Les réglages, leurs valeurs et l'API ne changent pas.
- Une seule barre d'enregistrement pour toute la page : elle nomme les rubriques modifiées, marquées aussi d'un point dans le menu. « Annuler » revient aux valeurs enregistrées. Changer d'onglet ne perd plus une saisie en cours.
- « Enregistrer et tester » n'enregistre que sa carte.

### Hub 1.45.1 / agent 1.18.1 : sous-titres des enregistrements TV gardés

- Les sous-titres ARIB (TV japonaise) et DVB des fichiers .ts sont copiés tels quels dans le MKV. Depuis la version 1.42.1 ils étaient retirés, à tort : le format MKV les accepte (ffmpeg 6.1 ou plus pour l'ARIB).
- Un résultat auquel il manque un de ces sous-titres est refusé et l'original est conservé. Seul le télétexte DVB, que ffmpeg ne sait pas écrire dans un MKV, reste ignoré.

### Hub 1.45.0 / agent 1.18.0 : ménager les disques, partager la carte

- **Carte partagée** (réglages du host, « Laisser la carte NVIDIA à un autre programme », en Mo, 0 par défaut). Quand un autre programme occupe plus que ce seuil, l'agent ne prend plus de fichier et arrête ffmpeg pour libérer la mémoire. La source reste sur place : l'encodage repart du début quand la carte est libre depuis 15 s, sans relire le NAS. Au-delà de 30 min, le fichier est rendu au hub sans tentative perdue. La mémoire prise par ffmpeg lui-même n'est pas comptée. Le contrôle du résultat passe sur le processeur.
- **Reconstruction ou contrôle du pool** (Paramètres → File et disques). Le hub lit l'état du pool sur le TrueNAS toutes les 5 min. Pendant une reconstruction ou un contrôle, il ne distribue plus de fichier et prévient sur le téléphone ; il reprend quand le pool est ONLINE sans opération en cours. La pause que vous avez mise vous-même n'est jamais modifiée. Il faut TrueNAS 25.04 ou plus récent, une adresse en `https://` et la clé API d'un utilisateur en lecture seule. Le hub retient l'empreinte du certificat ; s'il change, la clé n'est plus envoyée tant que vous n'avez pas cliqué « Enregistrer et tester ».
- **Mode « disques fragiles »** (même carte). Un seul fichier est lu à la fois, le débit des fichiers entiers qui passent par le hub est plafonné, et la file ne travaille que dans les horaires choisis ; un fichier déjà parti se termine. La lecture directe du partage et le test d'avance des sources sont coupés. L'agent encode toujours depuis sa copie locale.
- **« Nouveaux disques installés »** coupe ce mode et remet les annonces Jellyfin épisode par épisode. La file n'est pas relancée.
- **« Essayer »** (onglet File, quand elle est en pause) encode ce seul fichier ; la file reste en pause pour tous les autres.

### Hub 1.44.2 / agent 1.17.3 : un agent ne reste plus « arrêté » sans raison

- **Pilote NVIDIA planté.** Quand le pilote plante, `nvidia-smi` peut rester bloqué sans fin, et l'agent entier se figeait avec lui : plus de nouvelles au hub (« hors ligne »), icône « Agent arrêté ». Désormais l'agent n'attend jamais plus de quelques secondes ces appels. Il continue sans la carte, l'onglet Hosts dit « pilote NVIDIA bloqué » et la carte reprend toute seule quand le pilote revient, sans redémarrer le PC.
- **Hub injoignable.** L'icône affiche « hub injoignable » au lieu de « host désactivé », et le journal n'écrit qu'une ligne par panne.
- **Clé réutilisable (Windows).** Au démarrage du PC, `boot.ps1` redemandait le script au hub sans fin avant de lancer l'agent : si le hub ou le relais était coupé, l'agent ne démarrait jamais (PC-JORDAN, relais perdu du 15 au 21/12). Après 3 essais ratés, il lance maintenant l'agent déjà installé, qui rejoint le hub dès qu'il revient. L'agent 1.17.3 réécrit une fois les anciens `boot.ps1`, rien à réinstaller.

### Hub 1.44.1 / agent 1.17.2 : plus de fenêtre noire sous Windows

- L'icône de l'agent (zone de notification) était lancée par `powershell -WindowStyle Hidden`, qui ouvre quand même une fenêtre noire : brève sous Windows 10, permanente sous Windows 11 quand le Terminal est la console par défaut. La fermer arrêtait l'icône, qui revenait au démarrage suivant de l'agent.
- L'icône et le raccourci « Reencodearr » du menu Démarrer passent désormais par `pythonw.exe` (fourni avec l'agent) et le petit lanceur `icone.pyw` : aucune fenêtre, ni console ni Terminal. L'agent lui-même tourne toujours en compte SYSTEM, invisible.
- À la mise à jour de l'agent, l'icône déjà ouverte (et sa fenêtre noire) est fermée puis relancée une fois, sans fenêtre. Rien à réinstaller.

### Hub 1.44.0 : API en lecture pour les outils tiers

- Clé d'API « lecture » créée au premier démarrage (Paramètres → API pour les outils tiers, bouton « Régénérer »),
  acceptée dans l'en-tête `X-Api-Key` ou en `?apikey=`, seulement sur `GET /api/v1/status`, `/items`,
  `/items/{source}/{arrId}`, `/stats` et `/queue`. Elle ne donne accès à aucune action ni aux réglages. Détails et
  exemples `curl` : [README](../README.md#api-pour-les-outils-tiers-lecture-seule).
- Le hub garde maintenant le nom du fichier réencodé et le codec d'origine de chaque encodage. Les fichiers réencodés
  avant 1.44.0 sont retrouvés au démarrage (codec d'origine inconnu).
- Toutes les 10 min, il relie les fichiers réencodés à Sonarr (`episodeFileId`) et Radarr (`movieId`) : un seul
  appel par série à relier, et chaque lien est revu toutes les 6 h.
- Clé « écriture » séparée : un outil tiers propose un réencodage (`POST /api/v1/requests {source, arrId}`) au lieu
  d'un téléchargement. La demande attend dans l'onglet File (« Accepter » / « Refuser ») et une alerte s'affiche
  dans l'en-tête : rien n'est lancé sans accord. Une session web ne peut pas créer de demande.
- L'étiquette `reencodearr` et les profils « … - Reencodage protege » ne changent pas.

### Hub 1.43.1 : pas d'alerte au réveil du PC GPU

- Quand le PC GPU vient de se réveiller (réveil de vérification toutes les 2 h, ou demandé par un autre programme),
  son agent met un moment à redonner signe de vie. Le hub n'envoie plus « hors ligne » pendant les 10 min qui suivent
  le réveil, ni donc « de nouveau en ligne » juste après. L'onglet Hosts affiche « Réveil en cours ».
- Un PC allumé depuis plus de 10 min dont l'agent reste muet est toujours signalé : c'est une vraie panne.
- Juste après un redémarrage du hub, il attend sa première lecture de l'état du PC (30 s au plus) avant de juger un PC
  réveillé à la demande « hors ligne ».

### Hub 1.43.0 : PC GPU réveillé à la demande

Pour un PC GPU partagé avec d'autres programmes, qui dort quand personne n'en a besoin (service de réveil
`niaflyx-reveil`, Wake-on-LAN). C'est le hub qui demande le PC, jamais l'agent : un PC endormi ne peut rien demander.

- Réglage : Paramètres → Machines et réseau, « Service de réveil du PC GPU » (par exemple `http://192.168.1.121:18106`),
  puis dans les réglages du host, la case « PC géré par le service de réveil ».
- Toutes les 30 s, le hub regarde s'il a du travail pour ce PC : un fichier en cours (réservé, en encodage ou en
  envoi), ou un fichier en file qu'il pourrait prendre (file non en pause, host actif avec un GPU coché, dans sa plage
  horaire, taille acceptée). Si oui : `POST /besoin` (client `reencodearr`, durée 900 s), renouvelé toutes les 5 min,
  y compris pendant les transferts, qui seuls n'empêchent pas la veille. Si non : `POST /fini`, une fois.
- L'agent reprend seul au réveil du PC : il redemande du travail au hub.
- Le hub n'endort jamais le PC et n'envoie pas de Wake-on-LAN : c'est le service qui décide, quand plus aucun
  programme n'a besoin du PC.
- L'onglet Hosts affiche « En veille », « Réveil en cours » ou « Réveil en échec » au lieu de « Hors ligne ». Un PC en
  veille ne déclenche pas d'alerte « hors ligne » ; un PC qui ne se réveille pas (3 min sans réponse) envoie une
  alerte, une fois par jour au plus.

### Hub 1.52.0 : réparation d'un titre signalé

- Un outil tiers peut demander la fiche d'un fichier, bloquer son réencodage pendant une réparation et faire contrôler le
  remplaçant, avec des langues exigées : voir « Réparer un titre signalé » dans le README. L'onglet Échecs montre les
  titres en réparation, avec un bouton pour les libérer.
- Les pistes de l'original (langues, formats, titres) sont notées à chaque réencodage, avant son remplacement.
- Un résultat dont les langues des sous-titres diffèrent de l'original est refusé. Seul leur nombre était comparé.

### Hub 1.51.0 / agent 1.20.0 : qualité contrôlée par le PC qui encode

- La note VMAF est mesurée par le PC qui vient d'encoder, sur son processeur, en priorité basse et sur la moitié des
  cœurs, pendant que la carte encode déjà le fichier suivant. Le hub n'a plus ce calcul à faire.
- Le hub mesure lui-même si le PC n'envoie pas de note (ancien agent, FFmpeg sans libvmaf, jeu en cours, mesure trop
  longue, lecture directe sur le partage), si la note est sous le minimum, et pour un fichier sur 20. Un écart de plus
  de 2 points est signalé au Journal, et la note du hub est gardée.
- Réglages d'un host, case « Contrôler la qualité sur ce PC », cochée par défaut.

### Hub 1.50.7 / agent 1.19.5 : « PC inutilisé » reconnu sous Windows

- La condition « PC verrouillé ou inutilisé depuis N min » ne voyait que le verrouillage : pour la session de l'écran,
  Windows ne donne pas l'heure de la dernière saisie à un service, et l'agent croyait le PC toujours utilisé. L'icône,
  qui tourne dans la session, transmet maintenant l'inactivité à l'agent. Si elle est fermée, l'onglet Hosts le dit.

### Hub 1.50.6 / agent 1.19.4 : installation Windows qui dit la vérité

- **Commande Windows réutilisable.** L'installation annonçait « Agent installé » sans attendre l'inscription auprès du hub. Si
  les trois premiers essais rataient, l'agent tournait en boucle sans jamais la retenter, et l'erreur n'était écrite
  nulle part. L'installation attend maintenant l'inscription (90 s au plus) et affiche la dernière erreur ; la tâche
  retente toutes les 30 s et note chaque erreur dans `C:\ProgramData\Reencodearr-agent\boot.log`.
- **Cartes cochées d'office.** Sur un nouveau host, les GPU annoncés à l'inscription restaient décochés : aucun fichier
  n'était pris. Ils sont maintenant activés (sauf le CPU). Les hosts existants ne changent pas.

### Hub 1.50.5 / agent 1.19.3 : encodage terminé jamais perdu

- Un fichier encodé qui attend la fin de l'envoi précédent donne signe de vie au hub. Au-delà de 5 min, le hub le croyait
  abandonné et le faisait réencoder.

### Hub 1.50.4 / agent 1.19.2 : disque dur ménagé, avancement juste

- Le fichier suivant se télécharge à 20 Mo/s au plus pendant un encodage, puis à plein débit si la carte attend. Un PC à deux
  puces vidéo ne contrôle qu'un fichier à la fois en arrière-plan. Un disque dur s'effondrait avec cinq gros fichiers ouverts.
- L'avancement ne reste plus figé (1,5 %) quand une piste de sous-titres bloque la position donnée par ffmpeg.

### Hub 1.50.2 : la mesure de qualité ne se fige plus

- Chaque fichier est décodé par son propre ffmpeg, et un troisième compare les images. Avec un seul ffmpeg, la mesure
  restait parfois figée à la fin de l'extrait et perdait les dernières images.

### Hub 1.50.1 : une mesure figée ne retient plus la file

- Une mesure de qualité est arrêtée après 3 min (15 avant), puis refaite une fois. Les vérifications passent une par une :
  une lecture figée faisait attendre tous les fichiers suivants.
- Un fichier remplacé sans note est signalé au Journal (source « vmaf ») : « remplacé SANS note de qualité ».

### Hub 1.50.0 / agent 1.19.0 : qualité contrôlée partout, originaux gardés, PC sans temps mort

- **Mesure de qualité recalée.** Le même instant demandé à deux fichiers ne donne pas toujours la même image (MP4 et TS
  surtout) : la note VMAF comparait parfois une image à sa voisine et refusait un fichier sain. Le hub cale d'abord les
  deux extraits image par image. S'il n'y arrive pas (images manquantes), il essaie un autre extrait, puis renonce à la mesure.
- **Chaque fichier est mesuré** (réglage « un fichier sur » à 1 par défaut ; une installation existante garde sa valeur).
  Sous le score minimal, le fichier est réencodé **une fois** en meilleure qualité (`high_delta`) ; si la note reste trop
  basse, l'original est gardé.
- **Originaux gardés quelques jours** : avec « Garder l'original quelque temps », l'original remplacé va dans
  `.quarantaine/originaux` et s'efface tout seul après 2 jours (réglable, 0 = jamais). Il n'est effacé que si son remplaçant est
  en place. Bouton « Originaux gardés » dans Paramètres pour en remettre un. Sous 1000 Go libres (réglable), les plus anciens
  partent en avance, puis les nouveaux ne sont plus gardés. Le reste de la quarantaine n'est jamais effacé automatiquement.
- **Transferts et contrôle pendant l'encodage, sur tous les PC** (avant : hosts à distance seulement) : la carte
  enchaîne sur le fichier suivant. Le contrôle reste un décodage complet ; si le décodeur de la carte NVIDIA est plein, il
  se fait sur le processeur, en priorité basse. Les statistiques ne comptent plus deux fois le temps de fichiers simultanés.

### Hub 1.42.1 / agent 1.17.1 : sous-titres ARIB, jaquettes, sources illisibles

- Les sous-titres que le MKV ne peut pas contenir (télétexte DVB) sont ignorés par l'agent **et** par le contrôle du hub. Les sous-titres ARIB et DVB l'étaient aussi, à tort, jusqu'à la version 1.45.1. Avant, le hub les comptait et refusait un résultat sain (« sous-titres 1 -> 0 », One Piece).
- La jaquette (cover.png) n'est jamais encodée comme une seconde piste vidéo, même quand l'analyse des pistes échoue sur l'agent (« vidéo 1 -> 2 », Inspecteur Barnaby sur le portable). L'analyse est retentée une fois avec un délai plus long.
- Une image d'origine illisible (« Invalid NAL unit », « broken header », « Invalid frame dimensions 0x0 ») classe l'échec en « Source abîmée : à retélécharger ».

### Hub 1.42.0 / agent 1.17.0 : pause pendant les jeux, retéléchargement, statistiques par PC

- **Pause pendant les jeux** (case dans les réglages du host et dans l'icône du PC, cochée par défaut). L'agent repère un jeu de trois façons : un jeu Steam lancé, une application en plein écran (signalée par l'icône, hors navigateurs et lecteurs vidéo), ou un programme de la liste du host (« eldenring.exe, cs2.exe »). Pendant le jeu, il ne prend plus de fichier et l'encodage en cours est **gelé sur place** : la carte est libérée tout de suite et rien n'est perdu. Il reprend 1 min 30 après la fin du jeu. Si le jeu dure plus de 30 min, le fichier est rendu au hub sans tentative perdue (un autre PC le fait, la mémoire de la carte revient au jeu). L'onglet Hosts affiche « En pause (jeu) ».
- **Bouton « Retélécharger »** dans la catégorie « Source abîmée » de l'onglet Échecs. Après confirmation, le fichier abîmé est mis en quarantaine (ou supprimé, selon le réglage des fichiers défectueux) et la ligne est écartée. Sonarr / Radarr relisent ensuite le dossier et recherchent une autre version : un épisode sans fichier est toujours recherché, même avec le profil « Reencodage protégé ». Un fichier encore partagé par un torrent n'est jamais retiré.
- **Annonces Jellyfin groupées par série / film** (Paramètres, case à décocher pour revenir à une annonce par fichier). Les fichiers remplacés d'une série partent en une seule annonce, 2 min après le dernier (15 min au plus).
- **Statistiques par PC et par carte** (Statistiques, « Par machine ») : fichiers, place gagnée, gain moyen, minutes par fichier, débit en encodage, échecs et taux d'échec.
- **Ordre de la file** (Paramètres) : dans l'ordre de mise en file, ou les plus gros fichiers d'abord pour libérer le plus de place vite. Un fichier passé en tête reste prioritaire.

### Hub 1.41.0 / agent 1.16.2 : moins d'échecs à tort

- **Contrôle du résultat par l'agent.** Il décode toute la vidéo encodée avant l'envoi. Deux messages de ffmpeg sans gravité faisaient refuser des fichiers sains : « non monotonically increasing dts » (vieux MP4 WEBRip dont la vidéo démarre avant zéro, Simpsons S25 par exemple) et les messages du son d'origine copié tel quel (« [mp3float] Header missing »). L'agent les ignore désormais, comme le hub le faisait déjà au scan. Une vraie erreur de décodage vidéo fait toujours refuser le fichier. Ces fichiers se relancent depuis l'onglet Échecs une fois les agents en 1.16.2.
- **Source tronquée.** Quand le résultat est plus court que l'original, le hub relit l'original sans le décoder. Si l'original s'arrête lui-même là où s'arrête le résultat (en-tête à 23 min, contenu à 18 min 49), l'échec devient « source abîmée » au lieu de « durée différente ».
- **Catégorie « Source abîmée : à retélécharger ».** Elle regroupe ces cas et ceux du test des sources. Relancer n'y change rien : il faut retélécharger l'épisode dans Sonarr / Radarr, puis écarter la ligne. Ces échecs ne déclenchent pas l'alerte WhatsApp « pic d'échecs ».
- **Jellyfin lent par moments.** Le hub attend 20 s (au lieu de 10) la liste des lectures en cours, et n'écrit « Jellyfin injoignable » qu'après 3 échecs d'affilée, puis « Jellyfin répond de nouveau » à son retour.
- **Échecs obsolètes.** Un échec dont le fichier a été remplacé depuis par Sonarr / Radarr (même épisode ou même film, autre version) n'est plus affiché. Un fichier disparu sans remplaçant reste affiché avec « fichier disparu ».

### Hub 1.40.0 : jamais / qualité haute, test des sources, place DATA2, métriques, captures

- **Traitement par série ou film** (Détails → « Traitement ») : *normal*, *qualité haute* (CQ / CRF / ICQ / QP abaissés
  de `high_delta`, 4 par défaut : fichier un peu plus gros) ou *jamais réencoder* (les fichiers en file sont retirés,
  « Mettre en file » et « Relancer » les ignorent, un encodage déjà en cours finit mais l'original est gardé). Badge
  sur la tuile.
- **Test des sources** : en arrière-plan, le hub décode l'audio des 30 prochains fichiers « à risque » de la file
  (vieux conteneurs .avi / .mpg / .wmv…, vidéo MPEG-2 / MPEG-4 ASP / WMV, son MP3 / MP2 / WMA), un à la fois et en
  priorité basse. Une source illisible, dont le son s'arrête avant 90 % de la durée ou qui dépasse 50 erreurs de
  décodage passe en échec « source abîmée » sans occuper de GPU. « Relancer » l'encode quand même, sans nouveau test.
- **Place sur le disque des médias** (en-tête de la bibliothèque) : occupation du disque (nom réglable, DATA2), place
  gagnée, place encore à gagner (sans les séries « jamais ») et durée estimée pour tout traiter. Alerte (bandeau et
  WhatsApp une fois par jour) au-delà de 95 % plein.
- **Métriques Prometheus** : `GET /metrics` (sans connexion, réseau local seulement ; jamais exposé par le relais) :
  file par état, place gagnée / restante, débit, disque, hosts (en ligne, en cours, terminés, place gagnée, agent en
  retard), échecs ouverts par cause, VMAF des 7 derniers jours. Désactivable dans Paramètres.
- **Captures avant / après** : pour chaque fichier mesuré par VMAF (un sur 20 au plus, ou note basse), 3 images de l'original et du résultat
  aux mêmes instants (20, 50 et 80 % du fichier), prises juste après la mesure (quelques secondes, jamais bloquant).
  File d'attente → bouton « Qualité ». Gardées 30 jours.

### Hub 1.39.0 : relecture Sonarr / Radarr, fin de série, nouvelles tentatives

- **Relecture Sonarr / Radarr** : juste après chaque remplacement (regroupé par série, une relecture par minute au plus),
  le hub demande à Sonarr de relire la série (RescanSeries) ou à Radarr de relire le film (RescanMovie). Ils voient
  aussitôt le nouveau nom et la nouvelle taille au lieu d'un « fichier disparu ». Cases dans Paramètres → Sonarr / Radarr.
- **Message de fin** : quand une série ou un film est entièrement traité, un WhatsApp donne le nombre de fichiers, la
  place gagnée et la note VMAF moyenne ; ce qui finit dans le même quart d'heure part en un seul message, une seule fois
  par mise en file. Case dans Paramètres → Alertes.
- **Nouvelles tentatives** : une annonce à Jellyfin ou une relecture Sonarr / Radarr qui échoue (délai dépassé...) est
  retentée après 1 min, 5 min, 15 min, 1 h puis 3 h. La protection Sonarr / Radarr attend jusqu'à 60 s et repasse
  toutes les 5 minutes.
- **Agent en retard** : un host en ligne qui reste plus de 2 h sur une ancienne version de l'agent est signalé (onglet
  Hosts, bandeau d'état, un WhatsApp par version).
- **Liens physiques** (garde-fou) : un fichier de la bibliothèque qui a un second nom sur le même disque (torrent encore
  en partage) attend le retrait du torrent, sinon la place ne serait pas libérée. Le remplacement ne touche jamais la
  copie du torrent. Réglage hardlink_wait.

### Protection contre les mises à niveau de Sonarr / Radarr

Dès qu'une série ou un film a un fichier en file, en cours ou réencodé, le hub le passe dans Sonarr / Radarr sur une
copie de son profil de qualité nommée « <profil> - Reencodage protege », identique mais sans mise à niveau : Sonarr et
Radarr ne téléchargent plus une autre version par-dessus un fichier réencodé. Le suivi ne change pas : les nouveaux
épisodes d'une série en cours arrivent toujours. La copie suit l'original (qualités, formats, nom) à chaque passe
(toutes les 5 minutes). Dès qu'un fichier est réencodé, la série ou le film reçoit aussi l'étiquette « reencodearr »,
pour les retrouver avec le filtre par étiquette de Sonarr / Radarr. Réglages : Paramètres → Sonarr / Radarr, « Protéger
les séries / films réencodés » (actifs par défaut). Remplace l'ancien script de TrueNAS
`niaflyx-reencode-profile-guard`, qui lisait l'ancienne base du hub.

### Copie de la base sur un second support (NAS)

Paramètres → « Copie de la base sur un second support » : chaque jour, la sauvegarde du jour est copiée dans ce
dossier, relue depuis le partage et vérifiée comme au test de restauration ; la plus ancienne copie n'est effacée
qu'ensuite (4 gardées par défaut). Une copie ratée ne supprime rien. Après deux jours d'échec (partage non monté,
copie illisible), une alerte part sur le téléphone et l'accueil l'affiche jusqu'à la prochaine copie réussie.

Exemple avec un partage NFS d'un Synology réservé à la VM du hub :

```
# /etc/fstab de la VM
192.168.1.26:/volume1/Sauvegardes-Reencodearr  /mnt/lagertha-reencodearr  nfs  rw,soft,timeo=150,retrans=3,_netdev,nofail  0 0
# compose.yaml du hub, section volumes
      - /mnt/lagertha-reencodearr:/backup-copy
```

puis « Dossier de copie » = `/backup-copy`. Montage `soft` : si le NAS ne répond plus, la copie échoue (et le
signale) au lieu de bloquer le hub ; la copie étant relue et vérifiée, une écriture interrompue ne passe pas inaperçue.

### Contrôle de qualité VMAF

Paramètres → Contrôle et remplacement : un fichier sur N (1 par défaut : tous, 0 = jamais) est comparé à son original avant le
remplacement, sur un extrait de 20 s pris aux deux cinquièmes du fichier. VMAF note l'image de 0 à 100 ; vers 93 et
plus, la différence ne se voit pas. Sous le score minimal (87 par défaut), l'original est conservé et le fichier
apparaît comme « ignoré », avec son score ; décochez « Sous ce score, garder l'original » pour remplacer quand même
et être seulement prévenu. Chaque score est noté au Journal (source « vmaf ») et le bilan du dimanche donne la
moyenne et le minimum de la semaine.

La mesure tourne sur le hub (processeur), avec un ffmpeg statique dédié, embarqué dans l'image
(`/usr/local/bin/ffmpeg-vmaf`, modifiable par la variable `FFMPEG_VMAF`) : celui de Debian n'a pas libvmaf. Si ce
ffmpeg manque ou si la mesure échoue, le fichier est remplacé normalement.

### Sauvegarde de la base

Chaque jour, le hub copie `hub.db` dans `/data/backups/hub-AAAAMMJJ.db` (copie à chaud, cohérente) et garde les
7 dernières. Pour revenir à une sauvegarde : arrêter le hub, remplacer `/data/hub.db` par la copie, relancer.

Chaque dimanche à partir de 5 h, un **test de restauration** ouvre une copie de la dernière sauvegarde (jamais la base
en service) : intégrité SQLite, tables présentes, nombre de jobs et de fichiers cohérent avec la base en service. En
cas d'échec, la sauvegarde fautive est renommée en `.db.bad`, une sauvegarde neuve est faite et testée aussitôt, une
alerte WhatsApp part et la page d'accueil l'affiche jusqu'au prochain test réussi.

Chaque dimanche à 20 h, un **bilan de la semaine** part sur WhatsApp : fichiers réencodés, place gagnée, machine la plus
productive, fichiers écartés ou en échec, file restante et fin estimée. La file d'attente montre aussi, série par
série, ce qui reste, la place qu'on peut encore gagner (au taux mesuré) et l'heure de fin estimée.

Avant une maintenance, mettez la file en pause : l'onglet File d'attente affiche les fichiers encore en cours, puis
« maintenance possible » quand il n'y en a plus.

### Alertes sur le téléphone

Paramètres → « Alertes sur le téléphone » : adresse d'un service qui reçoit `POST /events` avec
`{category, recipient, key, message}` (le notifier WhatsApp de Niaflyx, par exemple `http://192.168.1.121:18101`).
Le hub prévient quand un host est hors ligne depuis 30 min (puis revenu), quand une carte NVIDIA tombe en panne, en
cas de pic d'échecs (10 dans l'heure), si le dossier de transit devient indisponible, et quand la quarantaine dépasse
son seuil. Chaque alerte porte une clé propre à l'événement : elle part une fois, pas toutes les minutes. Le bouton
« Envoyer un message de test » vérifie la chaîne de bout en bout.

### Répartition entre les machines

Le hub mesure le débit de chaque host sur 7 jours (Go de source traités par heure, transferts compris). Parmi les
20 premiers fichiers de la file, un host nettement plus rapide que les autres prend le plus gros, un host nettement plus
lent (vieux GPU, ou host à distance au réseau lent) le plus petit ; les autres suivent l'ordre de la file. Un fichier
passé en tête (priorité, relance « en tête de file ») part toujours en premier.

Quand un fichier échoue à cause de la machine et non du fichier (pilote planté, réseau coupé, PC éteint), il repart
sur une autre machine sans compter de tentative, et ce host l'évite pendant une heure (s'il est seul en ligne, il peut
le reprendre). Au plus 3 reprises de ce genre par fichier, ensuite les tentatives normales s'appliquent.

### Mise à jour automatique des agents

Réglage de chaque host (« Réglages du host », activé par défaut) : quand le hub sert une version plus récente de
l'agent, le host ne reçoit plus de nouveau fichier, termine ceux en cours, puis se met à jour tout seul. Une mise à
jour en échec n'est pas retentée automatiquement ; le bouton « Mettre à jour l'agent » reste là.

## Déménager le hub

Le hub annonce son **URL publique** (onglet Réglages) aux agents à chaque heartbeat. Un agent 1.7.0 ou plus récent qui
joint le hub par une autre adresse vérifie que la nouvelle répond et reconnaît son jeton, puis l'enregistre lui-même :
`config.json`, et sous Windows `run.ps1` et `boot.ps1` dans `C:\ProgramData\Reencodearr-agent`. Rien à faire sur les
machines, y compris les PC Windows où l'agent tourne en compte SYSTEM. Si la nouvelle adresse ne répond pas (pare-feu,
jeton inconnu), l'agent garde l'ancienne, l'écrit dans son journal et réessaie 10 minutes plus tard.

1. Mettez à jour les agents en 1.7.0 ou plus (bouton « Mettre à jour l'agent » de l'onglet Hosts) : les plus anciens
   ne savent pas changer d'adresse.
2. Arrêtez l'ancien hub, copiez `/data/hub.db` sur la nouvelle machine (les jetons des agents sont dans la base), et
   démarrez le nouveau hub. Dans ses Réglages, mettez sa propre adresse en URL publique.
3. Redémarrez l'ancien hub, mettez-le en pause (il ne distribue plus de travail) et réglez son URL publique sur la
   nouvelle adresse. Les agents basculent en moins d'une minute.
4. Quand tous les hosts sont « en ligne » sur le nouveau hub, arrêtez l'ancien pour de bon.

Un agent en conteneur garde la nouvelle adresse dans `/data/config.json` : la variable `HUB_URL` ne sert plus qu'au
premier démarrage (et en secours si l'adresse enregistrée ne répond pas). Pensez tout de même à la corriger dans le
fichier compose.

En secours, sur une machine dont l'ancien hub n'existe plus, lancez en administrateur :

```
# Windows (PowerShell administrateur), puis redémarrez le PC
& "$env:ProgramData\Reencodearr-agent\python\python.exe" "$env:ProgramData\Reencodearr-agent\agent.py" set-hub --hub http://192.168.1.78:8095 --dir "$env:ProgramData\Reencodearr-agent"
# Linux, puis redémarrez le service de l'agent
sudo python3 /opt/reencodearr-agent/agent.py set-hub --hub http://192.168.1.78:8095
```

`set-hub` vérifie que le hub répond et reconnaît le jeton de la machine (`--no-check` pour forcer). Un agent trop ancien
pour avoir cette commande se réinstalle simplement avec la commande d'ajout d'un host du nouveau hub.

## Réglages modifiés hors de l'interface

Les réglages sont gardés en mémoire, mais une modification écrite directement dans `hub.db` par un autre programme (par
exemple `paused` mis à `true` par un script) est prise en compte à la lecture suivante.

## Tests

Dépendances des tests : `pip install -r requirements-dev.txt` (ajoute `httpx2`, le client de test de FastAPI, et
pytest). Chaque `tests/test_*.py` est un script autonome : `python tests/test_lot1.py`. `python -m pytest tests` les
lance tous, chacun dans son propre processus (voir `tests/conftest.py`).

`python tests/e2e.py` (nécessite `ffmpeg`, `ffprobe` et `libx265`) : hub + deux agents, vrais petits fichiers,
concurrence, panne d'un agent, scan, quarantaine.
`python tests/test_reservation.py` (rapide, sans ffmpeg) : un job repris par un autre GPU après expiration du bail
n'est plus modifiable par l'ancien worker.
`python tests/test_windows_enroll.py` (quelques secondes) : script Windows, commande réutilisable d'une machine non
persistante (même host, ancien jeton refusé, encodage remis en file), révocation.
`python tests/test_agent_update.py` (environ 1 min, sans ffmpeg) : bouton de mise à jour avec un agent récent, un ancien
agent en conteneur et un ancien agent en service systemd.
`python tests/test_pistes.py` (quelques secondes, ffmpeg facultatif) : sous-titres au codec inconnu et jaquettes
ignorés, pièces jointes conservées, signes de vie pendant un encodage sans progression, annulation.
`python tests/test_conditions.py` (quelques secondes, sans ffmpeg) : conditions de travail (validation, plages
horaires, secteur, PC utilisé, température, fichier rendu sans tentative perdue).
`python tests/test_gpu_amd.py` (quelques secondes) : GPU AMD et VAAPI (slots, commandes ffmpeg, réglage).
`python tests/test_lecture_directe.py` (quelques secondes, sans ffmpeg) : lecture directe des sources sur le partage.
`python tests/test_jetons_sessions.py` (quelques secondes, sans ffmpeg) : renouvellement du jeton d'un agent,
sessions ouvertes, alerte de nouvelle adresse.
`python tests/test_confort.py` (quelques secondes, sans ffmpeg) : temps restant, statistiques par machine, alerte
de quarantaine.
`python tests/test_echecs.py` (quelques secondes, sans ffmpeg) : onglet Échecs (causes, relance groupée, mise à
l'écart).
`python tests/test_migration_hub.py` (quelques secondes, sans ffmpeg) : changement d'adresse du hub propagé aux
agents (config.json, run.ps1, boot.ps1), adresse refusée si elle ne répond pas, commande `set-hub`.

## Images Docker

GitHub Actions ([.github/workflows/docker.yml](../.github/workflows/docker.yml)) publie deux images sur ghcr.io à chaque push sur `main` :

| Image | Version lue dans | Tags |
|---|---|---|
| `ghcr.io/romain350/reencodearr` (hub) | `app/config.py` (`VERSION`) | `<version>`, `latest`, `sha-<commit>` |
| `ghcr.io/romain350/reencodearr-agent` (agent GPU) | `agent/docker/VERSION` | `<version>`, `latest`, `sha-<commit>` |
| idem, variante jellyfin-ffmpeg 7 (pilote NVIDIA < 570) | `agent/docker/VERSION` | `<version>-ffmpeg7`, `latest-ffmpeg7` |

Un tag Git `v1.7.0` (hub) ou `agent-v1.0.2` (agent) publie aussi ce tag d'image. Pour sortir une version : changer le
numéro dans le fichier, fusionner dans `main`. Si les paquets ghcr.io sont privés, il faut se connecter à ghcr.io pour
tirer les images (voir [deploy/truenas/README.md](../deploy/truenas/README.md#se-connecter-à-ghcrio)).

## Déploiement sur TrueNAS

Voir [deploy/truenas/README.md](../deploy/truenas/README.md) : apps TrueNAS, réglages propres à l'installation
(`/root/reencodearr.env`), mise à jour, emplacement des secrets.

## Licence

MIT, voir [LICENSE](../LICENSE).
