# flowrec — enregistrer un parcours, le rejouer

> **Publication.** Développé en local avant publication (décembre 2026). Le dépôt contient le code complet, pas un squelette.

Enregistre une session de navigation réelle dans Chrome, la compile en **workflow
déclaratif** (YAML), puis rejoue ce workflow sur le site avec un profil Chrome
persistant. Un seul mécanisme pour tous vos parcours : formulaire, back-office,
recherche, saisie repetitive.

```
record  →  traces/<session>/   JSONL append-only + DOM sauvegardé + captures
compile →  workflows/<nom>.yml étapes déclaratives, sélecteurs en cascade
replay  →  runs/<nom>-<date>/  exécution, rapport, auto-réparation
```

## Installer

```bash
cd ~/Desktop/flowrec
python3.12 -m venv .venv
.venv/bin/pip install "playwright==1.62.0" pyyaml
```

Playwright est épinglé : la 1.65 ne démarre pas sur macOS 12 (driver Node lié à
une libc++ plus récente).

## Enregistrer

```bash
./flowrec.sh record ma-session --url https://exemple.ch/formulaire
```

Chrome s'ouvre sur un profil dédié (`~/flowrec-chrome` par défaut). **Vous
naviguez** ; le recorder se contente d'observer.

| Touche | Effet |
|---|---|
| `Alt+N` | note sur le champ actif — l'intention, pas la description |
| `Alt+E` | note sur l'étape |
| `Alt+S` | capture pleine page |
| `Échap` | annuler le panneau |

```bash
./flowrec.sh stop ma-session     # arrête et ferme Chrome
./flowrec.sh status ma-session
./flowrec.sh notes ma-session
```

## Compiler

```bash
./flowrec.sh compile ma-session --validate
```

Produit `workflows/ma-session.yml`. Le compilateur ne recopie **jamais** une
valeur saisie : un champ devient une variable (`full_name`, `email`, …). Un champ
non reconnu reçoit son propre slot (`field_ville`), jamais un slot partagé.

Chaque étape porte une liste ordonnée de sélecteurs, du plus solide au plus
fragile :

```yaml
- action: fill
  on: https://exemple.ch/formulaire
  selectors:
    - {kind: testid, value: lastname}          # le plus sûr
    - {kind: id, value: lastname}
    - {kind: name, value: lastname}
    - {kind: label, value: Nom, tag: input}
    - {kind: css, value: "form > input:nth-of-type(2)"}   # dernier recours
  value_var: last_name
  confidence: 0.98
  expect: {non_empty: true}
```

## Rejouer

```bash
./flowrec.sh run workflows/ma-session.yml
./flowrec.sh run workflows/ma-session.yml --set email=autre@exemple.ch
./flowrec.sh run workflows/ma-session.yml --vars mes-valeurs.yml
./flowrec.sh run workflows/ma-session.yml --headless --non-interactive
```

Rapport JSON dans `runs/<nom>-<horodatage>/report.json` : statut par étape, preuve
d'envoi, étape exacte où ça s'est arrêté.

### Variables

Ordre de priorité, du plus fort au plus faible :

1. `--set clé=valeur`
2. `--vars fichier.yml`
3. `workflows/<nom>.vars.yml` (le fichier du workflow)
4. `$FLOWREC_VARS`
5. `~/.flowrec/answers.yml` (réponses mémorisées)
6. une question interactive

## Ce que le runner garantit

- **Sélecteurs en cascade** : il essaie chaque candidat dans l'ordre et s'arrête
  au premier qui résout à **exactement un** élément. Deux correspondances ne sont
  pas « à peu près bon » : cliquer sur le mauvais champ d'un formulaire est pire
  que s'arrêter.
- **Arrêt net** : une étape dont tous les candidats échouent **arrête le run** et
  nomme l'étape, les sélecteurs essayés et l'écran au moment de l'échec. Sauter
  silencieusement produirait un travail à moitié fait que vous croiriez terminé.
- **Portes humaines** : connexion, 2FA/OTP, captcha, paiement. Le run rend la
  main, la fenêtre reprend le focus, vous agissez, il repart.
- **Envoi prouvé** : un `2xx` n'est pas une preuve. Il faut une URL de
  confirmation, un texte de succès ou un conteneur dédié. Sans preuve : `rejeté`.
- **Auto-réparation** (`--heal`) : si un candidat faible gagne parce qu'un
  candidat fort a échoué, l'ordre est réécrit dans le fichier. La dérive se
  corrige une fois, au lieu d'être payée à chaque run.

## Ce qui n'est jamais écrit

Ni mot de passe, ni OTP, ni cookie, ni jeton, ni en-tête d'autorisation. Un
e-mail devient `«email:22»`, une donnée personnelle `«pii:7»`, un texte libre
(lettre, commentaire) garde seulement sa longueur et un hash. Les paramètres
d'URL de session (`_s.crb`, `sessionid`…) sont expurgés **avant** toute
canonicalisation.

Le profil Chrome contient vos sessions : il est hors du dépôt, et les traces
(`traces/`) aussi.

## Limites connues

| Limite | Conséquence |
|---|---|
| shadow DOM non traversé | les composants qui cachent leur DOM interne manquent |
| iframes cross-origin | l'injection peut échouer par frame ; c'est journalisé, pas silencieux |
| drag & drop sans `input[type=file]` | observable, pas encore rejouable |
| widgets riches (combobox asynchrone, date picker) | dégradés en `fill`/`select` |
| champ à id opaque sans libellé | non identifiable ; la réponse est de déclarer la variable |

## Structure

```
flowrec/
  cli.py          commandes
  recorder.py     démon CDP : injection, drain, instantanés, captures
  compiler.py     trace → workflow (variables, cascade, conditions)
  validate.py     validation hors-ligne sur DOM sauvegardé
  runner.py       exécution, cascade, portes humaines, auto-réparation
  selectors.py    définition unique des niveaux de sélecteurs
  variables.py    résolution des entrées (fichier, prompt, mémoire)
  trace.py        format, redaction, I/O append-only
  js/recorder.js  capture passive, monde isolé
  js/annotate.js  panneau de notes, monde principal
  js/resolve.js   résolveur partagé capture/rejeu
```

`js/resolve.js` est chargé **à l'identique** par la validation hors-ligne et par
le rejeu. C'est ce qui donne un sens à la validation : deux implémentations ne
prouveraient que leur désaccord.

## Tests

```bash
.venv/bin/python tests/selftest.py          # 39 assertions, Chrome jetable
.venv/bin/python tests/selftest.py --keep   # garde les artefacts
```

Le harnais vérifie le parcours complet : enregistrement, redaction, compilation,
validation hors-ligne, rejeu, dérive de sélecteur + réparation, et arrêt sur
étape absente. Il vérifie aussi qu'**aucun Chrome n'est laissé ouvert**.
