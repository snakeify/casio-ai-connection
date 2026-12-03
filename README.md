# CalcIA : une IA sur Casio Graph 35+E II, par le câble USB

Proof of concept : la calculatrice n'a pas de Wi-Fi ni aucune connexion réseau.
Elle pose ses questions **à travers le câble USB** au PC, qui les envoie à
Claude Code (ton abonnement, sans clé API) et renvoie la réponse en direct sur
l'écran de la calculatrice. L'écran de la calculatrice est aussi diffusé en
direct sur le PC.

**Câble débranché = pas d'IA.** Toute l'intelligence est sur le PC, donc
impossible de l'emporter en contrôle. En plus, le mode examen de la Graph 35+E II
désactive les add-ins.

```
 Graph 35+E II                     PC (Windows)
┌──────────────┐   USB 2.0    ┌────────────────────────────┐
│ add-in       │  fxlink      │ host/calcia_server.py      │
│ CalcIA.g1a   │◄────────────►│  ├─ claude -p (stream)     │
│ (C + gint)   │ ask / chunk  │  └─ fenêtre écran en direct│
└──────────────┘ video frames └────────────────────────────┘
```

## Pourquoi un add-in et pas le Python de la calculatrice ?

Le Python intégré de la Graph 35+E II n'a **aucun accès à l'USB** (ni au port
série). Même PythonExtra n'utilise l'USB qu'en mode debug. L'add-in est donc
écrit en C avec [gint](https://git.planet-casio.com/Lephenixnoir/gint), qui
fournit un vrai pilote USB 2.0 et le protocole fxlink. C'est le même protocole
que celui qui sert à streamer l'écran des Casio.

## Contenu

| Fichier | Rôle |
|---|---|
| `calc/src/main.c` | L'add-in : saisie au clavier, chat, envoi USB, stream de l'écran |
| `calc/CMakeLists.txt`, `calc/assets-fx/icon.png` | Projet fxSDK et icône du menu |
| `host/calcia_server.py` | Le pont USB ↔ Claude Code et la fenêtre d'écran en direct |
| `host/system_prompt.md` | Les consignes de l'IA de la calculatrice (relues avant chaque question) |
| `tools/build_on_kali.sh` | Installe la toolchain (fxSDK + gint) et compile `CalcIA.g1a` |
| `tools/make_icon.py` | Regénère l'icône |
| `tools/make_fonts.py` | Dessine les deux petites polices des zooms 80 % et 60 % |
| `tools/inject.py` | Injecte un texte (ou un fichier) dans ta session |
| `docs/messagerie.md` | Format du journal partagé, notes pour une TI-83 Premium CE |

## 1. Compiler l'add-in (VM Kali, une fois)

La toolchain fxSDK ne tourne que sous Linux. Dans la VM :

```bash
# en root, une fois (le disque doit être en lecture-écriture) :
apt-get install -y build-essential cmake pkg-config git curl wget bzip2 xz-utils \
  flex bison texinfo python3 python3-pil libpng-dev libusb-1.0-0-dev \
  libncurses-dev libsdl2-dev

# en utilisateur normal, dans une copie du dossier casio_poc :
bash tools/build_on_kali.sh
```

Le premier lancement compile GCC pour le processeur SH4 (30 à 60 min). Les
suivants prennent quelques secondes. Le résultat est `calc/CalcIA.g1a`.

## 2. Mettre l'add-in sur la calculatrice

1. Branche le câble USB. Sur la calculatrice, choisis **F1 (USB Flash)**.
2. Copie `CalcIA.g1a` à la racine du lecteur de la calculatrice (`D:\`).
3. Éjecte le lecteur depuis Windows, puis débranche.
4. L'icône **CalcIA** apparaît dans le menu principal.

## 3. Pilote USB Windows (une fois)

Quand l'add-in tourne, la calculatrice se présente comme le périphérique USB
`07CF:6101` avec une interface « vendor » (classe ff/77). Windows n'a pas de
pilote pour ce périphérique : il faut lui associer **WinUSB** avec
[Zadig](https://zadig.akeo.ie/).

1. Lance CalcIA sur la calculatrice, câble branché.
2. Dans Zadig : *Options → List All Devices*, puis choisis le périphérique dont
   l'USB ID est **07CF 6101**.
3. Pilote cible **WinUSB**, puis *Install Driver*.

Le mode clé USB (F1) utilise un autre identifiant (`07CF:6102`) et n'est pas
touché par ce pilote.

## 4. Lancer le pont sur le PC

```powershell
python -m pip install -r host\requirements.txt
python host\calcia_server.py
```

Une fenêtre affiche l'écran de la calculatrice en direct (×4), plus la
conversation complète, accents compris. Le bouton *Capture PNG* enregistre
l'image dans `host/captures/`.

Options :

- `--model haiku` : réponses plus rapides (par défaut : `sonnet`) ;
- `--effort low` : moins de réflexion ;
- `--no-viewer` : sans la fenêtre ;
- `--console` : sans calculatrice, pour tester la partie IA dans le terminal
  avec un aperçu du rendu en 21 colonnes.

Les consignes de l'IA sont dans `host\system_prompt.md` : modifie ce fichier,
la question suivante en tient compte, sans relancer le serveur. S'il est absent
ou vide, le serveur reprend ses consignes par défaut.

Le serveur appelle `claude -p` sans aucun outil (`--tools ""`, pas de MCP). Ce
que tape la calculatrice ne peut donc rien exécuter sur le PC. La conversation
continue d'une question à l'autre (`--resume`), et **F5** en démarre une
nouvelle.

## 5. Utilisation sur la calculatrice

Barre du haut : mode de saisie, puis l'état du lien. `USB?` veut dire câble
absent, `PC?` que le serveur n'est pas lancé, `OK` que tout est prêt, et
`IA |/-\` qu'une réponse est en cours.

| Touche | Action |
|---|---|
| ALPHA | Mode de saisie : `abc` → `ABC` → `123` |
| F2 | Zoom : 100 % (21 colonnes) → 80 % (25) → 60 % (32) |
| SHIFT | La touche suivante seulement : autre casse (abc/ABC), ou lettre (123) |
| Lettres | Celles imprimées en rouge au-dessus des touches (X,θ,T = a … 0 = z) |
| `.` / `×10^x` / `(-)` / `x²` / `^` en mode abc | espace / `?` / `'` / `,` / `.` |
| `→` / `F↔D` en mode 123 | `=` / `sqrt(` |
| EXE | Envoyer |
| DEL / AC | Effacer un caractère / la ligne |
| ← → | Déplacer le curseur |
| ↑ ↓ (SHIFT : par 5) | Faire défiler la conversation |
| EXIT | Annuler la réponse en cours, ou effacer la ligne |
| F1 | Aide |
| F3 | Stream vidéo de l'écran : on/off |
| F4 | Voir la discussion de l'autre calculatrice (lecture seule), F4 ou EXIT pour revenir |
| F5 | Nouvelle discussion |
| F6 | Réafficher les textes du dossier `banner`, dans la discussion en cours |
| MENU | Menu principal (le lien se rétablit au retour). La ligne en cours de saisie est gardée par le PC et revient quand tu relances CalcIA, même après être passé par une autre application |

## 6. Deux calculatrices : voir la discussion de l'autre (F4)

Chaque PC écrit sa propre conversation dans un **journal**, et lit celui de
l'autre **sans jamais y écrire**. Sur la calculatrice, **F4** affiche la
discussion de l'autre en direct, en lecture seule : le clavier est bloqué, sauf
↑ ↓ pour défiler. F4 ou EXIT ramène à sa propre discussion. Une `*` à côté de
« CalcIA » signale un nouveau message de l'autre.

```
 Casio      ── USB ── PC 1 (Claude) ── écrit ──► claude.jsonl ── lu par PC 2
 Autre calc ── USB ── PC 2 (Codex)  ── écrit ──► codex.jsonl  ── lu par PC 1
                                   (lecture seule, par le partage réseau)
```

- Le journal est écrit par défaut dans `casio_poc\partage\<nom>.jsonl` (nom
  donné par `--me`, `claude` par défaut). Ce dossier n'est jamais commité.
- Pour suivre l'autre :

  ```powershell
  python host\calcia_server.py --peer \\PC-DE-L-AUTRE\partage\codex.jsonl
  ```

- Chaque serveur réécrit aussi `<nom>.alive` toutes les 5 secondes (son
  « battement de cœur »). Dans la vue F4, la barre du haut dit donc vraiment
  où en est l'autre :

  | Affichage | Signification |
  |---|---|
  | `attente` | Jamais vu : son serveur n'a pas encore démarré |
  | `PC seul` | Son serveur tourne, mais sa calculatrice n'est pas branchée |
  | `en ligne` | Son serveur et sa calculatrice sont connectés |
  | `hors ligne` | Il était là, puis plus rien depuis 20 s (ou il a fermé son serveur) |
  | `aucune` | Ton serveur n'a pas d'option `--peer` |

  Le battement de cœur ne dépend pas de l'heure des PC : un vieux fichier laissé
  par un serveur arrêté ne compte jamais comme « en ligne ».

- Partage réseau Windows : donne à l'autre un accès en **lecture** seulement.
  Chacun n'écrit que chez soi, donc personne n'a besoin d'écrire chez l'autre.

Le format du journal et les notes pour une autre calculatrice (TI-83 Premium CE)
sont dans [docs/messagerie.md](docs/messagerie.md).

## 7. Historique et texte injecté

Au démarrage, la calculatrice reçoit **ce que contenait déjà ton journal**
(environ les 3000 derniers caractères), puis une ligne `--- HH:MM ---` : tu
reprends là où tu t'étais arrêté, puis tu poses tes questions.

Pour **injecter un texte** dans ta session, par exemple un cours ou un message :

```powershell
python tools\inject.py "TU ES BETE"
python tools\inject.py --file cours.txt
```

- Le texte s'affiche sur la calculatrice (`[Texte] ...`), tout de suite si le
  serveur tourne, sinon dans l'historique au prochain démarrage. Un texte très
  long est coupé à l'écran, mais l'IA le reçoit en entier.
- L'IA reçoit tous les textes injectés depuis la dernière nouvelle discussion
  (F5), avec ta question suivante.
- Il est écrit dans **ton** journal, donc l'autre calculatrice le voit aussi
  avec F4. Le script n'écrit jamais ailleurs que sur ton PC.

**Textes de départ (`banner/`)** : chaque fichier `.txt` du dossier
`casio_poc\banner` est injecté automatiquement au début de **chaque nouvelle
discussion** (F5, ou démarrage du serveur sans discussion en cours), dans
l'ordre des noms. Un `.txt` ajouté pendant que le serveur tourne s'affiche
tout de suite. **F6** les réaffiche tous dans la discussion en cours, sans en
commencer une nouvelle. Ces `.txt` restent sur ton PC et ne sont jamais
commités. Il n'y a pas de taille maximale : un texte très long est coupé à
l'écran après 1200 caractères (`[...]`), et les accents ou symboles sont
convertis pour l'écran (`é` devient `e`).

Les bannières sont **seulement affichées** : l'IA ne les reçoit pas. Elle ne
lit le dossier `banner` (tel qu'il est à ce moment-là, fichier par fichier)
que si ta question en parle, avec le mot « bannière » ou « banner ».

La calculatrice garde aussi **sa propre discussion** avec Claude d'un
démarrage du serveur à l'autre, jusqu'à F5. Ce Claude tourne dans un dossier
à part (`%LOCALAPPDATA%\CalcIA`) et ne voit ni tes autres projets ni la mémoire
de Claude Code.

## Protocole

Les messages fxlink ont un en-tête de 44 octets en little-endian
(`version=0x100, size, transfer_size, application[16], type[16]`), suivi des
données. L'en-tête et les données partent en deux transferts bulk, comme le
fait l'outil `fxlink` du fxSDK.

| Sens | application / type | Données |
|---|---|---|
| PC → calc | `calcia/hello` | Le serveur est prêt |
| calc → PC | `calcia/hello` | Version de l'add-in |
| calc → PC | `calcia/ask` | La question (ASCII) |
| PC → calc | `calcia/chunk` | Un morceau de réponse (ASCII, 400 octets max) |
| PC → calc | `calcia/done` / `calcia/error` | Fin de réponse / erreur |
| calc → PC | `calcia/reset` / `calcia/cancel` | Nouvelle discussion / annuler |
| PC → calc | `calcia/pclear` | Discussion de l'autre : son nom, on repart de zéro |
| PC → calc | `calcia/pchunk` / `calcia/pnew` | Son historique / un nouveau message (allume la `*`) |
| PC → calc | `calcia/hclear` / `calcia/hchunk` | Ta discussion depuis le journal, puis les textes injectés |
| PC → calc | `calcia/pinfo` | Son état : `wait`, `pc`, `ok`, `off` ou `none` (voir la section 6) |
| calc → PC | `fxlink/video` | Copie de l'écran 128×64 (1 bit/pixel) à chaque `dupdate()` |

La calculatrice n'envoie rien tant que le PC ne lui a pas dit `hello`. Chaque
écriture USB a un délai maximal : si le PC ne lit plus, l'add-in redémarre le
lien au lieu de geler.

## Dépannage

- **« Calculatrice en mode clé USB »** : sur la calculatrice, lance l'add-in
  CalcIA au lieu de choisir F1 dans la fenêtre de connexion.
- **« Ouverture USB impossible »** : le pilote WinUSB n'est pas installé (étape 3).
- **La barre affiche `PC?`** : le serveur n'est pas lancé, ou il n'a pas encore
  pris la main sur le périphérique. Couper puis relancer le serveur pendant que
  CalcIA tourne est sans risque : la barre passe à `PC?` puis revient à `OK`.
  MENU fonctionne dans tous les cas, avec ou sans serveur.
- **Réponse lente** : essaie `--model haiku`.
