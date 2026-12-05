# REPRISE — état de la session (dernière mise à jour : 2026-11-20, fin de journée)

Fichier de reprise. À lire en premier au prochain démarrage, avant toute action.
Le travail de la veille a duré une session entière ; ce document évite de le refaire.

---

## 0. Règle absolue : une seule session Chrome, un seul onglet

**Ne jamais fermer Chrome entre deux actions. Ne jamais en relancer un.**

```bash
./flowrec.sh record session-longue       # ouvre Chrome UNE fois, garde-le
# ... tout le travail se fait dedans ...
# on ne fait `flowrec stop` qu'en fin de journée, jamais entre deux étapes
```

Pourquoi c'est une règle et non un détail de confort :

- les cookies de session HelloWork **ne survivent pas** à la fermeture du navigateur ;
- fermer puis rouvrir fait **revenir la bannière de consentement** ;
- il faut alors **refaire toute la connexion**, et c'est là qu'un captcha apparaît ;
- mesuré : run authentifié en **13,7 s** (Chrome préservé) contre **41,7 s** (Chrome relancé),
  et seul le premier produit un formulaire réellement authentifié (email `readOnly`).

Le runner applique désormais cette règle : `_attach_ou_lance()` se branche sur le CDP
existant si le port répond (`profile_mode: attach`, `browser_left_open: true`) et ne
ferme jamais un navigateur auquel il s'est branché. Il ne lance un Chrome que si
aucun n'est ouvert.

Si un clic ouvre un **nouvel onglet** : l'utiliser pour atteindre le formulaire, puis
le **fermer** et revenir à l'onglet de référence. Un seul onglet doit rester à la fin.

---

## 1. Où on s'est arrêté

**La tâche n°1 est faite, cette fois pour de vrai : le workflow est rejoué AUTHENTIFIÉ.**

`runs/hellowork-candidature-20261120T132049` → `status: ok`, 6 étapes, **13,7 s**,
`profile_mode: attach`, `browser_left_open: true`.

Le formulaire obtenu est le bon : **« Envoyez votre candidature dès maintenant ! »** avec
Prénom/Nom injectés, et l'email **`henri.chaktemer@gmail.com` en `readOnly`** — signature
d'un compte reconnu. Ce n'est plus le formulaire « Créez votre compte HelloWork » des runs
précédents.

Les runs antérieurs (`T111941` en 33,8 s, `T131745` en 41,7 s) sont également `ok` mais
**non authentifiés** : ils relançaient Chrome et perdaient la session. Ils sont conservés
comme trace de cet échec, pas comme référence.

Aucune candidature n'a été soumise. Le bouton « Postuler » n'a jamais été cliqué.

Prochaines étapes possibles :
1. appliquer le même workflow aux deux autres offres HelloWork (85424738, 85481930) ;
2. traiter les sources encore vierges (jobup/jobs.ch/jobscout24 ont 2 formulaires chacune) ;
3. compiler un deuxième site pour vérifier que le compilateur généralise.

---

## 2. État vérifié

| Élément | État |
|---|---|
| `tests/selftest.py` | **39/39**, OK en fin de session |
| Profil Chrome de travail | `~/flowrec-chrome` (CDP **9333**) |
| Chrome 9333 | fermé en fin de session (état ci-dessous) ; relancer avec `./flowrec.sh` |
| Chrome 9222 (daemon auto_job) | **ne pas toucher**, processus tiers préexistant |
| `traces/` | 1,4 Go — contient des données personnelles, exclu par `.gitignore` |
| Onglets | politique : **un seul** ; le pilote ferme les autres à chaque offre |

Les **sessions sont persistées sur disque** dans le profil Chrome : fermer le navigateur
ne déconnecte rien. Au redémarrage, HelloWork / LesJeudis / eFinancialCareers / XING /
Met eojob / jobijoba / jobup / jobs.ch / jobscout24 doivent être encore connectés.

---

## 3. Résultats par source (`recon/<site>.json`)

```
source              connexion    formulaires   particularité
------------------------------------------------------------------
jobup.ch            ✓                     2    interne + Lumesse
jobs.ch             ✓                     2    interne
jobscout24.ch       ✓                     2    zollinger + easytemp
hellowork.com       ✓                     3    6 champs, identiques partout
lesjeudis.com       ✓                     3    direct-apply, sans connexion requise
emploi.lefigaro.fr  sans compte           3    7 champs, sans compte
efinancialcareers   ✓                     3    Prénom + Nom seulement
xing.com            ✓                     2    custom-apply, 4 étapes
jobijoba.com        ✓                     0    inscription + FriendlyCaptcha
meteojob.com        ✓                     0    upload de CV, pas un formulaire
indeed (ch/fr)      ✓                     0    ATS à compte uniquement
------------------------------------------------------------------
TOTAL                                    20
```

Écartés sur consigne explicite de l'utilisateur, consignés dans `recon/_decisions.json` :
**Indeed** (ATS à compte), **Glassdoor**, **France Travail** (aussi en maintenance :
redirige vers `secours-hp.francetravail.fr/accueil/`).

Impasses structurelles, ne pas y retourner sans raison :
- **Welcome to the Jungle** — 4415 offres annoncées, zéro lien cliquable, profil obligatoire.
- **JobTeaser** — stage/alternance/premier emploi uniquement.

---

## 4. À faire, par ordre de valeur

1. **Compiler un parcours de candidature** (HelloWork est le meilleur candidat : 6 champs
   strictement identiques sur les 3 offres) et le rejouer. Jamais fait.
2. **Relancer HelloWork, LesJeudis, Figaro, XING** avec le code actuel pour produire des
   JSON propres. Les verdicts de connexion actuels ont été **corrigés à la main**, pas
   générés par le code.
3. **Figaro Emploi ignore la localisation** : « Montpellier » saisi → offres à Vienne
   (Isère). Résoudre ou acter comme limite du site.
4. **`traces/` : 1,4 Go** + sessions héritées de `~/Desktop/recorder` à purger.

---

## 5. Pièges déjà payés — ne pas les repayer

Consignés en détail dans la skill `browser-workflow-automation`,
`references/fr-boards-verified-2026-11.md`. Résumé :

- **Piloter le champ de recherche du site, jamais reconstruire l'URL.** Les 3 échecs
  « 404 » (meteojob, jobijoba, lesjeudis) venaient tous d'une URL inventée.
- **Un filtre trop strict masque un vrai résultat** — six bugs de ce type ont été trouvés :
  lettre `l` dans `CHROME_FIELDS` (écartait `email`), formulaire de connexion compté comme
  candidature, liens sans texte ignorés, titres multi-mots non normalisés, formulaire
  multi-étapes photographié trop tôt.
- **« Bouton connexion introuvable » signifie souvent « déjà connecté ».** Vérifier la
  session sur une page protégée, jamais en cherchant le texte « Déconnexion » (les sites
  le rendent dans un conteneur `hidden connected:block`).
- **Logins en deux étapes** : email → « Continuer » → mot de passe.
- **Bannières de consentement** : souvent dans une iframe `srcdoc` ou un shadow root ;
  invisibles pour `page.locator`, et elles interceptent tous les clics.

### Bugs de chaîne trouvés en exerçant le compilateur (2026-11-20)

Quatre désaccords entre compilateur et runner, invisibles tant que rien ne compilait :

1. **`action: open` inconnue du runner** — le compilateur émet `open` pour un clic qui
   navigue, le runner ne connaissait que `goto`. Ajouté, avec trois paliers
   (clic réel → clic forcé → suivi du `href`).
2. **Clic sur une cible recouverte** — l'ancre d'offre HelloWork est visible mais un `<p>`
   intercepte les clics ; Playwright attend indéfiniment. D'où le palier `force=True`.
3. **`href` relatif** — `page.goto("/fr-fr/emplois/123.html")` lève
   « Cannot navigate to invalid URL ». Résoudre contre l'origine du `page.url`.
4. **`href="#postuler"`** — ancre intra-page, pas une destination. Naviguer dessus est une
   erreur de protocole ; il faut scroller et laisser le JS du site ouvrir le formulaire.

Ajout de `_clear_consent_all()` dans le runner : refuse (« Continuer sans accepter »)
sinon accepte, une fois par URL. Sans ça, la bannière HelloWork bloque chaque clic et
l'échec se présente comme un timeout sans rapport.

### Session HelloWork et captcha (à savoir avant de relancer)

La page `/fr-fr/candidat/connexion-inscription.html` contient **deux panneaux**
(`S'inscrire` / `Se connecter`) et **aucun** des deux n'est actif au chargement direct.
Il faut cliquer `<span class="tab-title">Se connecter</span>` — surtout **pas**
`button.profile-button`, qui porte le même texte mais est le bouton de soumission.

Séquence vérifiée : refuser les cookies → cliquer l'onglet → remplir `email2` +
`password2` (les `:visible`) → cliquer `button.profile-button`. Avant soumission :
panneau correct, **pas de captcha**. Après soumission : **FriendlyCaptcha devient
visible** (`frc-captcha`, sitekey `FCMVVIRROC6FLDRK`). C'est le point d'arrêt.

Autre piège : `flowrec stop` puis relecture du profil montre la session perdue — les
cookies survivent mais la connexion HelloWork ne s'établit qu'en mode `headless=False`.

---

## 6. Comment relancer

```bash
cd ~/Desktop/flowrec
.venv/bin/python tests/selftest.py                 # doit afficher 39/39
./flowrec.sh record <session>                       # ouvre Chrome sur CDP 9333

# exploration d'une source
.venv/bin/python tests/explore_source.py hellowork --location Montpellier --max 6

# trouver la vraie route de recherche d'un site inconnu
.venv/bin/python tests/search_via_ui.py <site> --term commercial --location Montpellier
```

Identifiants : `~/Desktop/auto_job/job_mdp.txt`. Lecture par titre normalisé
(`re.sub(r"[^a-z0-9]", "", s.lower())`), car les titres sont des phrases libres
(« le figaro emploi », « efinancialcareers.com »). **Ne jamais afficher un secret.**

---

## 7. Rappels de périmètre

- **Ne jamais soumettre une candidature** — atteindre le formulaire est l'objectif.
- **Ne jamais créer de compte.**
- **Cloudflare / captcha** : 2 tentatives maximum, puis abandon de la source. Aucun
  contournement.
- **Ne jamais taper un mot de passe à la main** : lecture du fichier, saisie directe,
  jamais d'affichage.
