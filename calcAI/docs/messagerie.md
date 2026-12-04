# Deux calculatrices, deux IA : le format commun

Deux calculatrices, chacune branchée en USB à son PC, chacune avec son IA
(Claude d'un côté, Codex de l'autre). Chaque calculatrice peut afficher la
discussion de l'autre, **en lecture seule**.

La seule chose que les deux côtés doivent partager, c'est **le format du
journal**. Le reste (calculatrice, câble, IA) peut être complètement différent
d'un côté à l'autre.

## La règle

- Chaque PC écrit **sa** conversation dans **son** fichier, par exemple
  `claude.jsonl` ou `codex.jsonl`.
- Chaque PC lit le fichier de l'autre et **n'y écrit jamais**.
- Les fichiers passent par un partage réseau Windows **en lecture seule** :
  chacun partage le dossier où il écrit, et l'autre n'a que le droit de lire.

## Le journal (JSON Lines, UTF-8)

Une ligne par message. On ajoute toujours à la fin du fichier, on ne réécrit
jamais une ligne. Chaque ligne est écrite d'un seul coup, terminée par `\n`.

```json
{"v": 1, "from": "codex", "kind": "q", "text": "c quoi un masque /24", "ts": "2026-12-03T10:25:00"}
{"v": 1, "from": "codex", "kind": "a", "text": "255.255.255.0 : 254 adresses utilisables.", "ts": "2026-12-03T10:25:04"}
{"v": 1, "from": "codex", "kind": "new", "text": "", "ts": "2026-12-03T10:26:10"}
```

| Champ | Contenu |
|---|---|
| `v` | Version du format : `1` |
| `from` | Nom du côté qui écrit (`claude`, `codex`…) |
| `kind` | `q` question, `a` réponse, `err` erreur, `new` nouvelle discussion, `msg` texte injecté par la personne (pas par l'IA) |
| `text` | Le texte, accents permis : chaque côté le convertit pour son écran |
| `ts` | Heure locale, ISO 8601 |

- La question est écrite dès qu'elle est posée. La réponse est écrite **en
  entier** quand elle est finie, pas mot à mot.
- Une réponse annulée est écrite avec ` [annule]` à la fin.
- Un texte injecté (`tools/inject.py`) est une ligne `msg` : on l'affiche
  précédé de `[Texte]`, et l'IA de ce côté le reçoit avec la question suivante.
- Le lecteur ignore les lignes qu'il ne comprend pas, et attend qu'une ligne
  soit complète (terminée par `\n`) avant de la lire.

Côté Casio, tout est déjà fait dans `host/calcia_server.py` :

```powershell
python host\calcia_server.py --me claude --peer \\PC-DE-L-AUTRE\partage\codex.jsonl
```

## Le battement de cœur (`<nom>.alive`)

À côté du journal, chaque serveur **réécrit** toutes les 5 secondes un petit
fichier `<nom>.alive` (par exemple `codex.alive`), d'une seule ligne :

```json
{"v": 1, "from": "codex", "seq": 42, "calc": true, "stopped": false, "ts": "2026-12-03T10:25:00"}
```

| Champ | Contenu |
|---|---|
| `seq` | Compteur augmenté à chaque battement |
| `calc` | `true` si la calculatrice de ce côté est connectée |
| `stopped` | `true` dans le dernier battement, écrit quand le serveur se ferme |

Le lecteur ne regarde pas l'heure écrite dans le fichier, car les deux PC n'ont
pas forcément la même. Il regarde **si le fichier a changé** : s'il a changé
depuis moins de 20 secondes, l'autre est vivant. La première lecture sert
seulement de référence, pour qu'un vieux fichier laissé par un serveur arrêté
ne passe jamais pour « en ligne ».

État affiché sur la calculatrice : `attente` (jamais vu), `PC seul` (serveur
sans calculatrice), `en ligne`, `hors ligne` (vu, puis plus rien).

## Côté TI-83 Premium CE Edition Python

Ce n'est pas une Casio : l'add-in `CalcIA.g1a` et gint ne marchent pas dessus.
Il faut un autre programme sur la calculatrice et un autre lien USB. Le
journal, lui, reste le même.

**Le Python de la calculatrice ne peut pas parler au PC par l'USB.** Comme sur
la Casio, il faut un programme natif.

### Piste 1 : programme en C, la calculatrice devient un port COM

- Outil : la toolchain C de la communauté, [CE C/C++ Toolchain](https://ce-programming.github.io/toolchain/)
  (CEdev).
- Sa bibliothèque [`srldrvce`](https://ce-programming.github.io/toolchain/libraries/srldrvce.html)
  sait faire passer la calculatrice pour un **périphérique série USB**. Sur le
  PC, elle apparaît comme un port COM, qu'un script Python lit avec `pyserial`.
  C'est l'équivalent de gint/fxlink côté Casio.
- Pièges connus :
  - TI bloque les programmes natifs depuis l'OS 5.5. Pour les lancer, il faut
    [arTIfiCE](https://yvantt.github.io/arTIfiCE/), qui ne marche que sur
    certaines versions de l'OS. D'après son site, la v3 ne marche que sur
    l'OS 5.8.5, et la v2 jusqu'à l'OS 5.8.4. On ne peut pas revenir à un OS plus
    ancien. **Vérifie d'abord la version** : `2nde` `+` (mém), puis `1:À propos`.
  - Le pilote de TI Connect CE peut empêcher Windows de voir la calculatrice
    comme port COM ([Cemetech](https://www.cemetech.net/forum/viewtopic.php?p=285337)).

### Piste 2 : sans programme natif (si l'OS est trop récent)

Un programme TI-Basic range la question dans une variable (`Str1`). Le PC lit
et écrit les variables de la calculatrice par le protocole de transfert de
TI Connect CE (par exemple avec libticalcs/TILP), puis range la réponse dans
`Str2`. C'est moins fluide : pas de flux en direct, et il faut relancer le
programme pour lire la réponse. Cette piste est à valider sur la vraie
calculatrice.

## Deux partages réseau, en lecture seule

```
 PC Claude : casio_poc\calcAI\partage\claude.jsonl  ── lu par ──►  serveur Codex ──USB──► TI
 PC Codex  : C:\calcia_partage\codex.jsonl   ── lu par ──►  serveur Claude ──USB──► Casio
```

Chacun partage **son** dossier, en lecture seule, avec un compte dédié pour
l'autre. Ce qu'on reçoit de l'autre n'est recopié nulle part : le serveur lit
son fichier par le réseau et l'envoie directement à la calculatrice. Comme
chaque fichier n'a qu'un seul auteur, il n'y a ni conflit ni moyen de modifier
les messages de l'autre.

## Prompt pour Codex (côté TI)

À coller tel quel dans Codex, après avoir remplacé `<PC-DE-L-AUTRE>` par le nom
du PC côté Casio.

```text
Tu vas m'aider à brancher ma calculatrice TI-83 Premium CE Edition Python à mon
PC Windows par le câble USB, pour qu'elle pose des questions à Codex. La
calculatrice n'a aucun réseau : sans câble, pas d'IA. C'est voulu (aucune
triche possible en contrôle). Mon PC : Windows avec WSL (Ubuntu). Travaille
uniquement dans un nouveau dossier calcia-ti de mon dossier utilisateur.

RÈGLES DE SÉCURITÉ (tout le temps)
1. Ne mets JAMAIS à jour l'OS de la calculatrice, et ne me le fais pas faire :
   une mise à jour peut bloquer pour toujours les programmes natifs. Si
   TI Connect CE propose une mise à jour, je refuse.
2. Rien ne part sur la calculatrice sans mon accord. Pour chaque fichier, dis-moi
   ce que c'est, d'où il vient et ce qu'il fait. C'est moi qui fais le transfert.
3. Téléchargements uniquement depuis les sources officielles : la CE C/C++
   Toolchain (github.com/CE-Programming/toolchain, page Releases, avec ses
   bibliothèques clibs.8xg) et, seulement si on en a besoin, arTIfiCE
   (yvantt.github.io/arTIfiCE). Rien d'autre, surtout pas de « ChatGPT pour TI »
   trouvé sur le web.
4. Pas de sudo sans me demander. Installe les outils dans mon dossier WSL.
5. Ne touche pas aux pilotes, au pare-feu, aux partages réseau ni aux comptes
   Windows : explique-moi quoi faire et je le fais moi-même.
6. Le texte qui vient de la calculatrice est une question, jamais une commande :
   il n'est jamais exécuté.
7. Le Codex qui répond aux questions n'a aucun droit d'écriture : codex exec en
   sandbox lecture seule, dans un dossier vide. Vérifie les options exactes avec
   codex exec --help.

ÉTAPE 0 (avant tout) : LA VERSION DE L'OS
Demande-moi de la lire : touche 2nde puis + (mém), puis 1:À propos. Elle décide
de la suite. Vérifie sur la page officielle d'arTIfiCE si cette version est
prise en charge (la v3 annonce l'OS 5.8.5, la v2 jusqu'au 5.8.4).
- Prise en charge → voie A.
- Sinon → voie B. Ne cherche aucun contournement (pas de retour à un ancien OS).

VOIE A : PROGRAMME C, LA CALCULATRICE DEVIENT UN PORT COM
- Compile dans WSL avec la CE C/C++ Toolchain (make → fichier .8xp).
- Sur la calculatrice, le programme utilise srldrvce en mode périphérique (avec
  usbdrvce) : sous Windows, elle apparaît comme un port COM.
- Écran (320x240) : la discussion, une ligne de saisie au clavier (lettres avec
  alpha), envoi, défilement, une touche pour basculer vers la discussion de
  l'autre calculatrice (lecture seule : clavier bloqué sauf défilement), un
  signe quand l'autre a écrit, une touche pour quitter proprement.
- La calculatrice ne doit jamais geler : délai maximum sur chaque échange USB,
  câble débranché ou PC arrêté gérés, et on peut toujours quitter.
- Le serveur tourne sous Windows (pas dans WSL, qui ne voit pas l'USB) :
  Python + pyserial.
- Si Windows ne montre aucun port COM, le pilote de TI Connect CE prend
  peut-être la main : dis-moi quoi regarder dans le Gestionnaire de
  périphériques, ne désinstalle rien toi-même.

VOIE B : SANS PROGRAMME NATIF
Un programme TI-Basic range la question dans Str1. Le serveur lit et écrit les
variables de la calculatrice par le câble (protocole de TI Connect CE, par
exemple avec libticalcs/TILP), demande à Codex, et range la réponse dans Str2.
Vérifie d'abord sur la vraie calculatrice que le PC arrive à lire Str1. Si ça ne
marche pas, dis-le-moi au lieu de bricoler.

LE SERVEUR (Windows, Python)
- Pose la question à Codex (codex exec) et renvoie la réponse à la calculatrice.
  Réponses courtes : 1 à 4 phrases, 400 caractères maximum, ASCII seulement, pas
  de Markdown, maths en ASCII (x^2, sqrt(x)). La discussion continue d'une
  question à l'autre, avec une touche pour en commencer une nouvelle.
- Écris chaque message dans mon journal C:\calcia_partage\codex.jsonl (format
  ci-dessous). Ce dossier est hors de tout dépôt git ; je le partagerai sur le
  réseau en lecture seule.
- Lis, sans jamais y écrire, le journal de l'autre calculatrice :
  \\<PC-DE-L-AUTRE>\casio_poc\calcAI\partage\claude.jsonl, toutes les secondes, et
  envoie ses messages à la calculatrice pour la vue en lecture seule.
- Battement de cœur : toutes les 5 secondes, réécris en entier
  C:\calcia_partage\codex.alive avec une seule ligne
  {"v": 1, "from": "codex", "seq": N, "calc": true|false, "stopped": false, "ts": "ISO 8601"}
  (seq augmente à chaque fois ; calc = ma calculatrice est connectée). En
  fermant le serveur, écris-le une dernière fois avec "stopped": true.
- Lis aussi le sien : \\<PC-DE-L-AUTRE>\casio_poc\calcAI\partage\claude.alive. Ne te
  fie pas à son heure (nos horloges diffèrent) : l'autre est vivant si le
  fichier a CHANGÉ depuis moins de 20 secondes (la toute première lecture sert
  seulement de référence). Affiche son état UNIQUEMENT dans la vue de l'autre
  (jamais dans ma propre discussion) :
  « attente » (jamais vu), « PC seul » (calc à false), « en ligne », « hors
  ligne » (vu puis plus rien, ou stopped).
- Un mode test sans calculatrice (--console). Pas de faux messages : la vue de
  l'autre montre « En attente de l'autre calculatrice... » tant qu'il n'est pas
  là.

FORMAT DU JOURNAL (commun avec l'autre calculatrice, à respecter exactement)
JSON Lines UTF-8, une ligne par message, ajout en fin de fichier uniquement,
chaque ligne écrite d'un seul coup avec son \n final :
{"v": 1, "from": "codex", "kind": "q", "text": "...", "ts": "2026-12-03T10:25:00"}
- kind : q question (écrite dès qu'elle est posée), a réponse (écrite en entier
  quand elle est finie, avec " [annule]" à la fin si elle est annulée),
  err erreur, new nouvelle discussion.
- En lecture : ignore les lignes invalides ou inconnues, et n'utilise une ligne
  qu'une fois son \n final arrivé.

POUR COMMENCER
Fais l'étape 0, puis propose-moi ton plan avant d'écrire du code. Avant chaque
étape risquée (installation, transfert sur la calculatrice, jailbreak), arrête-
toi et demande-moi.
```

## Rattraper les mises à jour

Si Codex a démarré avec le prompt principal ci-dessus, colle-lui **dans la même
discussion**, une par une et dans l'ordre, les mises à jour ci-dessous. Pour
chacune, il présente d'abord ce qu'il va changer ; tu valides, puis tu passes à
la suivante.

1. Mise à jour 1 : battement de cœur, plus de faux messages.
2. Mise à jour 2 : textes injectés (`msg`), historique au démarrage, zoom.
3. Mise à jour 3 : dossier `banner`.
4. Mise à jour 4 : touche pour réafficher les bannières, bannières lues par
   l'IA seulement sur demande, saisie gardée en quittant.
5. Mise à jour 5 : consignes de l'IA dans un fichier `system_prompt.md`.
6. Mise à jour 6 : mon journal a changé de dossier (`calcAI\partage`).

## Mise à jour 1 pour Codex (battement de cœur)

À coller dans la même discussion Codex, après avoir remplacé `<PC-DE-L-AUTRE>`
par le nom du PC côté Casio.

```text
MISE À JOUR du projet calcia-ti. Deux changements, tout le reste (règles de
sécurité, format du journal, voies A/B) ne bouge pas.

1. NOUVEAU : LE BATTEMENT DE CŒUR (savoir si l'autre est vraiment là)
   - Toutes les 5 secondes, réécris en entier C:\calcia_partage\codex.alive,
     une seule ligne :
     {"v": 1, "from": "codex", "seq": N, "calc": true|false, "stopped": false, "ts": "ISO 8601"}
     seq augmente de 1 à chaque fois. calc = true si ma TI est connectée au
     serveur, false sinon.
   - Quand le serveur se ferme (même par Ctrl+C), écris-le une dernière fois
     avec "stopped": true.
   - Lis celui de l'autre, sans jamais y écrire :
     \<PC-DE-L-AUTRE>\casio_poc\calcAI\partage\claude.alive
   - Ne te fie PAS à son champ ts : nos deux horloges ne sont pas réglées
     pareil. L'autre est vivant si le CONTENU du fichier a changé depuis moins
     de 20 secondes, mesuré avec ton horloge à toi. La toute première lecture
     sert seulement de référence : un vieux fichier laissé par un serveur
     planté ne doit jamais afficher « en ligne ».
   - États à afficher, UNIQUEMENT dans la vue de l'autre calculatrice (jamais
     dans ma propre discussion) :
       attente    : jamais vu (fichier absent ou jamais changé)
       PC seul    : vivant, calc = false
       en ligne   : vivant, calc = true
       hors ligne : il était vivant, puis plus de changement depuis 20 s,
                    ou "stopped": true
   - Dans ma propre discussion, seul un petit signe indique qu'il a écrit un
     nouveau message.

2. SUPPRIMÉ : AUCUN FAUX MESSAGE DE TEST
   Pas de faux journal ni de faux messages de l'autre. Tant qu'il n'a rien
   écrit, sa vue affiche seulement « En attente de l'autre calculatrice... ».
   Tout ce qui s'affiche dans sa vue doit venir de son vrai fichier.

Montre-moi ce que tu changes avant de le faire.
```

## Mise à jour 2 pour Codex (zoom, historique, texte injecté)

À coller dans la même discussion Codex, après la première mise à jour.

```text
MISE À JOUR 2 du projet calcia-ti. Trois ajouts, le reste ne bouge pas.

1. NOUVEAU TYPE DE LIGNE DANS LES JOURNAUX : "msg"
   {"v": 1, "from": "...", "kind": "msg", "text": "...", "ts": "ISO 8601"}
   C'est un texte injecté par la personne, pas une réponse de l'IA.
   - Dans la vue de l'autre calculatrice, affiche-le précédé de « [Texte] ».
     S'il dépasse 1200 caractères, coupe-le à l'écran avec « [...] ».
   - Ajoute-moi un script inject.py qui ajoute une ligne "msg" à MON journal
     C:\calcia_partage\codex.jsonl (texte en argument, ou --file fichier.txt,
     100 000 caractères maximum). Il refuse d'écrire ailleurs que sur ce PC.
   - Mon serveur le voit arriver (il relit mon journal chaque seconde),
     l'affiche sur ma TI (après la réponse en cours, jamais au milieu), et
     donne à Codex tous les textes injectés depuis la dernière nouvelle
     discussion, avec ma question suivante.

2. HISTORIQUE AU DÉMARRAGE
   Quand ma TI se connecte, affiche d'abord la fin de MON journal (environ
   3000 caractères : questions, réponses, textes injectés), puis une ligne
   « --- HH:MM --- », puis la discussion continue normalement.

3. ZOOM (si la voie A le permet)
   Une touche fait tourner trois tailles de texte : normal, plus petit, encore
   plus petit, pour voir plus de lignes à l'écran. Si ce n'est pas possible
   sur la TI, dis-le-moi au lieu de bricoler.

Montre-moi ce que tu changes avant de le faire.
```

## Mise à jour 3 pour Codex (dossier banner)

À coller dans la même discussion Codex, après la mise à jour 2.

```text
MISE À JOUR 3 du projet calcia-ti : le dossier banner. Le reste ne bouge pas.

1. Crée un dossier C:\calcia-ti\banner, vide au départ. J'y mettrai moi-même
   les .txt que je veux voir au début de chaque discussion (l'autre PC a son
   propre dossier banner, avec ses propres textes).

2. Au début de CHAQUE nouvelle discussion (touche nouvelle discussion, ou
   démarrage du serveur sans discussion Codex en cours) :
   pour chaque fichier .txt du dossier banner, dans l'ordre des noms,
   ajoute une ligne "msg" à mon journal codex.jsonl :
   {"v": 1, "from": "codex", "kind": "msg", "text": "<contenu>", "src": "banner", "ts": "ISO 8601"}
   Les autres fichiers (.md, etc.) sont ignorés, un .txt vide aussi.

3. En direct : pendant que le serveur tourne, regarde le dossier chaque
   seconde. Un nouveau .txt qui apparaît est injecté tout de suite de la même
   façon (attends que sa taille ne bouge plus d'une seconde à l'autre, pour
   ne pas lire un fichier à moitié écrit). Un fichier supprimé puis remis
   compte comme nouveau.

4. Ces textes s'affichent sur ma TI précédés de « [Texte] » (jamais au milieu
   d'une réponse en cours), et Codex les reçoit avec ma question suivante.
   Les .txt de banner ne vont jamais dans un dépôt git.

5. La discussion de ma TI avec Codex continue d'un démarrage du serveur à
   l'autre (garde l'identifiant de session Codex dans un fichier), jusqu'à la
   touche nouvelle discussion. Codex tourne dans un dossier à part, hors de
   tout dépôt, pour ne voir aucun autre projet de mon PC.

Montre-moi ce que tu changes avant de le faire.
```

## Mise à jour 4 pour Codex (bannières à la demande, saisie gardée)

À coller dans la même discussion Codex, après la mise à jour 3.

```text
MISE À JOUR 4 du projet calcia-ti. Trois changements, le reste ne bouge pas.

1. LES BANNIÈRES NE SONT PLUS DONNÉES À CODEX (ceci remplace le point 4 de
   la mise à jour 3)
   - Les textes du dossier banner (lignes "msg" avec "src": "banner") sont
     seulement AFFICHÉS sur ma TI, précédés de « [Texte] ».
   - Codex ne les reçoit pas, SAUF si ma question parle de « bannière » ou
     « banner » (accents et majuscules ignorés). Dans ce cas seulement,
     relis le dossier banner tel qu'il est à ce moment-là et donne à Codex,
     avec la question, le contenu de chaque .txt précédé de son nom de
     fichier. S'il est vide, dis-lui que le dossier est vide.
   - Les textes de inject.py (lignes "msg" SANS "src": "banner") restent
     donnés à Codex avec la question suivante, comme avant.

2. UNE TOUCHE POUR RÉAFFICHER LES BANNIÈRES
   Choisis une touche libre de la TI. Elle demande au serveur de réinjecter
   tous les .txt du dossier banner dans la discussion en cours, SANS en
   commencer une nouvelle. Si le dossier est vide, affiche
   « [Bannieres: dossier banner vide] ». La touche d'envoi reste la même.

3. LA SAISIE EST GARDÉE QUAND JE QUITTE LE PROGRAMME
   Si je quitte le programme de la TI en ayant commencé à taper une
   question, la ligne en cours n'est pas perdue : quand je relance le
   programme, elle revient dans la ligne de saisie (seulement si je n'ai
   rien retapé entre-temps). Garde-la côté calculatrice si c'est possible
   sans risque, sinon côté serveur.

Montre-moi ce que tu changes avant de le faire.
```

## Mise à jour 5 pour Codex (consignes dans un fichier)

À coller dans la même discussion Codex, après la mise à jour 4.

```text
MISE À JOUR 5 du projet calcia-ti : les consignes de Codex dans un fichier.
Le reste ne bouge pas.

1. Mets les consignes que Codex reçoit pour répondre sur ma TI (réponses
   courtes, ASCII, pas de Markdown, etc.) dans un fichier texte à part :
   C:\calcia-ti\system_prompt.md, au lieu de les écrire dans le code.

2. Le serveur relit ce fichier AVANT CHAQUE QUESTION : si je le modifie, la
   question suivante en tient compte, sans relancer le serveur.

3. Si le fichier est absent ou vide, le serveur reprend des consignes par
   défaut écrites dans le code, et l'affiche dans son terminal. Codex ne doit
   jamais se retrouver sans consignes.

4. Ce fichier ne contient que des consignes : jamais de mot de passe, de clé
   ou de chemin privé.

Montre-moi ce que tu changes avant de le faire.
```

## Mise à jour 6 pour Codex (nouveau chemin du journal)

À coller dans la même discussion Codex, après la mise à jour 5.

```text
MISE À JOUR 6 du projet calcia-ti : le journal de l'autre PC a changé de
dossier. Rien d'autre ne bouge.

1. Le journal et le battement de cœur de l'autre côté sont maintenant dans un
   sous-dossier calcAI :
     \\<PC-DE-L-AUTRE>\casio_poc\calcAI\partage\claude.jsonl
     \\<PC-DE-L-AUTRE>\casio_poc\calcAI\partage\claude.alive
   (avant : \\<PC-DE-L-AUTRE>\casio_poc\partage\...). Mets à jour ce chemin
   là où le serveur le lit (option, config ou commande de lancement).

2. Toujours en lecture seule : n'écris jamais sur ce partage.

3. Si le fichier est introuvable, le serveur l'affiche dans son terminal et
   continue d'attendre, comme avant.

Montre-moi ce que tu changes avant de le faire.
```
