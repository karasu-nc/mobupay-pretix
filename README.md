# Mobupay pour pretix

Acceptez les paiements par carte sur votre billetterie pretix, en Nouvelle-Calédonie et
dans le Pacifique. Vos clients paient sur une page hébergée sécurisée : **les données de
carte ne transitent jamais par votre serveur.**

Mobupay est agent d'eZyness, établissement de monnaie électronique agréé par l'ACPR. Les
fonds sont reversés en XPF sur un compte bancaire local.

Compatible **pretix 2026.6 et versions suivantes** (Python 3.11 ou plus récent).

---

## Installation

Le plugin s'installe sur une instance pretix que vous hébergez vous-même. Si vous
utilisez pretix Hosted (pretix.eu), écrivez-nous : nous vous orientons.

### Installation classique (pip)

Dans l'environnement Python de pretix :

```bash
pip install pretix-mobupay
python -m pretix migrate
python -m pretix rebuild
```

Puis redémarrez pretix (serveur web **et** workers Celery).

### Image Docker `pretix/standalone`

Construisez votre propre image à partir de l'image officielle :

```dockerfile
FROM pretix/standalone:stable
USER root
RUN pip3 install pretix-mobupay
USER pretixuser
RUN cd /pretix/src && make production
```

### Activer le plugin pour un événement

Votre événement, **Paramètres**, **Plugins**, onglet **Fournisseurs de paiement** :
activez **Mobupay**.

---

## Configuration

Votre événement, **Paramètres**, **Paiement**, **Mobupay**.

**Renseignez vos clés API, puis enregistrez.** Le plugin vérifie alors chaque clé,
récupère tout seul le secret de signature des webhooks, et vous confirme dans quel
environnement vous êtes. Le bouton **« Vérifier la connexion »** rejoue ce contrôle à tout
moment.

| Réglage | Valeur |
|---|---|
| **Clé API de production** | `sk_live_…`, pour les commandes réelles. Espace marchand Mobupay, rubrique Développeurs, Clés API |
| **Clé API de test** | `sk_test_…`, utilisée automatiquement pour les commandes passées en mode test de pretix |
| Nom du mode de paiement | « Carte bancaire » par défaut |
| Détail de la commande | Oui par défaut. Billets, taxes par ligne, frais |
| Coordonnées du client | Oui par défaut. Nom, adresse de facturation, e-mail, téléphone |
| Qui établit les factures | pretix par défaut. Voir ci-dessous |
| Nature de l'opération | Prestation de services par défaut (mention obligatoire des factures Mobupay) |
| Boutique Mobupay | Facultatif. Code de la boutique (par exemple `PAITA`) si une même clé équipe plusieurs boutiques |

Les réglages communs à tous les modes de paiement de pretix (disponibilité, montants
minimum et maximum, frais, canaux de vente) restent disponibles.

L'adresse de l'API Mobupay (`https://api.mobupay.nc` par défaut) est un réglage de
**l'instance**, pas de l'événement : seul l'administrateur du serveur peut la changer, et
uniquement sur instruction du support Mobupay, dans `pretix.cfg` :

```ini
[mobupay]
api_base=https://api.mobupay.nc
```

ou par la variable d'environnement `PRETIX_MOBUPAY_API_BASE`. Réglable par événement,
elle permettrait à quiconque peut modifier les modes de paiement d'envoyer vos clés vers
un autre serveur.

### Deux clés, une par environnement

pretix a son propre mode test, par événement, et marque chaque commande passée pendant
ce mode. **La clé `sk_test_` sert aux commandes de test, la clé `sk_live_` aux commandes
réelles, sans aucune bascule à faire.** Une commande réelle ne part jamais avec une clé de
test (rien ne serait encaissé), une commande de test jamais avec une clé de production
(elle serait réellement encaissée) : une clé saisie dans le mauvais champ est refusée à
l'enregistrement.

Le mode de paiement s'installe **désactivé** : il ne doit jamais arriver prêt à
encaisser. Passez votre boutique en mode test, encaissez un paiement d'essai avec une
carte de test, puis repassez en production.

Mobupay n'est proposé à vos clients que si la clé de l'environnement en cours est
renseignée. pretix vous prévient avant la mise en ligne si Mobupay est activé sans clé
de production.

**Votre instance doit être joignable depuis internet, en HTTPS.** Mobupay y livre ses
confirmations de paiement. L'adresse de notification est affichée dans les réglages : elle
est transmise avec chaque paiement, vous n'avez rien à enregistrer dans votre espace
marchand.

### Instance mutualisée : un compte, une boutique par organisateur

Sur une instance qui héberge plusieurs organisateurs (par exemple une billetterie
partagée), l'équipe qui gère le serveur peut encaisser pour tous avec **un seul compte
Mobupay**, découpé en **une boutique par organisateur**. Ce mode s'active dès que les clés
d'instance sont renseignées dans `pretix.cfg` :

```ini
[mobupay]
api_key_live=sk_live_…
api_key_test=sk_test_…
```

ou par `PRETIX_MOBUPAY_API_KEY_LIVE` / `PRETIX_MOBUPAY_API_KEY_TEST` (ou
`FILE__PRETIX_MOBUPAY_API_KEY_LIVE` pour lire un fichier secret). Dans ce mode :

- les organisateurs ne saisissent ni ne voient aucune clé ; leurs réglages indiquent la
  boutique sur laquelle ils encaissent ;
- un **administrateur de l'instance** attribue la boutique de chaque organisateur, avec
  une surcharge possible par événement : bouton **« Attribuer les boutiques Mobupay »**
  dans les réglages Mobupay (session administrateur active), ou en ligne de commande :

  ```sh
  python -m pretix mobupay_store <organisateur>                  # affiche
  python -m pretix mobupay_store <organisateur> PAITA            # attribue
  python -m pretix mobupay_store <organisateur> NOUMEA --event e # surcharge un événement
  python -m pretix mobupay_store <organisateur> --clear          # retire
  ```

  Le code (ou l'identifiant `sto_…`) est celui de la boutique créée dans l'espace
  marchand Mobupay. Chaque changement est inscrit au journal de l'organisateur ;
- **jamais de repli sur la boutique par défaut du compte** : sans boutique attribuée,
  Mobupay n'est pas proposé aux clients de l'organisateur, et pretix le signale avant la
  mise en ligne. Si Mobupay ouvre la session sur une autre boutique que celle attendue, le
  paiement échoue sans que le client soit redirigé.

Le réglage « Boutique Mobupay » d'un événement est alors ignoré : seul l'administrateur de
l'instance décide où l'argent est encaissé.

### Qui établit les factures

Une vente ne porte jamais deux factures. Choisissez :

- **pretix** (par défaut) : vous facturez dans pretix, Mobupay n'établit aucune facture.
- **Mobupay** : Mobupay établit la facture de chaque paiement, et peut l'envoyer au
  client. Le module Facturation doit être activé dans votre espace marchand Mobupay ;
  « Vérifier la connexion » vous dit s'il est prêt.

Si pretix génère lui-même ses factures (Paramètres, Facturation, « Générer des
factures » : automatiquement, ou à la demande du client), Mobupay ne peut pas facturer à
sa place : le plugin vous le dit à l'enregistrement. Une commande qui porte déjà une
facture pretix n'en reçoit jamais une seconde.

---

## Ce que le plugin transmet

Tout est déduit de la commande : **vous n'avez aucun champ à remplir.**

- Les **billets**, regroupés par produit, au prix taxe comprise, avec leur libellé dans
  la langue du client, et la date pour une série d'événements.
- Les **taxes par ligne**, avec le nom officiel de vos règles de taxe : « TGC » en
  Nouvelle-Calédonie, « TVA » en France. Aucune table par pays.
- Les **frais** (service, paiement, envoi), chacun sur sa ligne.
- Les **coordonnées du client**, depuis l'adresse de facturation de la commande.
- La **langue** de la commande, pour la page de paiement : français pour une commande en
  français, anglais pour toutes les autres. Pour l'instant, seuls les champs de carte de
  la page Mobupay en tiennent compte.

Les billets gratuits sont omis : une ligne à zéro serait une anomalie sur une facture.

---

## Comment une commande se confirme

Le **webhook signé** de Mobupay est la source de vérité : la commande se confirme dès que
le paiement est encaissé, sans que le client ait à revenir sur votre billetterie.

Si ce webhook n'arrive pas (pare-feu, coupure réseau, instance arrêtée au mauvais
moment), **une reprise prend le relais** : au retour du client, le plugin interroge
Mobupay avant d'afficher la commande, et la tâche périodique de pretix rattrape ce que
personne n'a vu (au plus toutes les cinq minutes, au rythme du `runperiodic` de votre
instance). **Un paiement encaissé ne laisse jamais une commande en attente.**

Un client qui revient en arrière retrouve sa page de paiement encore ouverte : le plugin
n'en ouvre pas une seconde, qui pourrait être payée en plus de la première. Si le client
paie malgré tout deux fois, le second paiement est enregistré à part dans pretix, prêt à
être remboursé.

Dans le widget pretix intégré à votre site, la page de paiement s'ouvre dans un nouvel
onglet : une page de carte bancaire refuse en général d'être affichée dans un cadre.

---

## Remboursement

Depuis la commande dans pretix, **« Créer un remboursement »**, en une ou plusieurs fois,
jusqu'au montant payé. Un remboursement fait depuis votre espace marchand Mobupay
apparaît aussi dans pretix, comme remboursement externe à traiter.

---

## Ce que le plugin ne fait pas

- **Pas de détail sur un paiement partiel.** Quand une carte cadeau ou un premier
  paiement couvre déjà une partie de la commande, seul le montant restant est transmis,
  sans les lignes, et aucune facture Mobupay n'est demandée : elle porterait une base
  imposable fausse.
- **Pas d'enregistrement de carte.** Le modèle par redirection ne le permet pas.
- **EUR et XPF uniquement.** Mobupay n'est pas proposé pour un événement dans une autre
  devise, plutôt que d'être proposé puis de refuser.

---

## Données transmises à Mobupay

Rien n'est transmis tant qu'aucun paiement n'est lancé. Pour chaque paiement :

- toujours, car nécessaires à l'encaissement : la référence de la commande, son montant,
  sa devise et l'adresse e-mail du client, ainsi que sa langue pour la page de paiement ;
- si « Détail de la commande » est actif : les billets et frais, leur libellé, leur
  quantité, leur prix et leurs taxes ;
- si « Coordonnées du client » est actif : le nom, l'adresse de facturation et le
  téléphone du client.

Les données de carte ne transitent jamais par votre serveur : le client les saisit sur la
page hébergée de Mobupay. Lors d'un effacement de données personnelles dans pretix, le
plugin ne garde que les références techniques Mobupay du paiement.

Politique de confidentialité : https://mobupay.nc/privacy

---

## Recette avant la mise en ligne

À dérouler sur une instance joignable depuis internet en HTTPS, seule façon de recevoir
les webhooks de Mobupay, avec la boutique en mode test et la clé `sk_test_`.

Configuration :

- [ ] Après enregistrement, « Vérifier la connexion » confirme l'environnement de test
  et le secret de signature.
- [ ] Une clé `sk_test_` saisie dans le champ de production est refusée, et inversement.

Paiement :

- [ ] Commande en XPF, page Mobupay (bandeau TEST), carte de test : la commande est
  payée dès le retour sur la billetterie.
- [ ] Même parcours en fermant l'onglet juste après le paiement : la commande se
  confirme par le webhook, sans retour du client.
- [ ] Carte refusée, puis nouvel essai depuis la commande : un seul paiement encaissé.
- [ ] Abandon sur la page Mobupay : le client retrouve sa commande avec un message clair
  et peut payer à nouveau.
- [ ] Retour arrière pendant le paiement : la même page Mobupay est reprise, pas une
  seconde.
- [ ] Commande passée en anglais : les champs de carte sont en anglais.
- [ ] Achat depuis le widget pretix intégré à un site : la page de paiement s'ouvre
  hors du cadre.

Remboursement :

- [ ] Remboursement partiel, puis du reste, depuis pretix : montants justes chez Mobupay.
- [ ] Remboursement depuis l'espace marchand Mobupay : il apparaît dans pretix comme
  remboursement externe, y compris boutique hors ligne.

Facturation, si Mobupay établit les factures :

- [ ] La facture Mobupay porte les billets, la TGC et les frais, et pretix n'en émet
  aucune.

Mise en ligne :

- [ ] Clé `sk_live_` renseignée : pretix ne signale plus Mobupay avant la mise en ligne.
- [ ] Un paiement réel de faible montant, puis son remboursement.

---

## Développement

```bash
python -m venv .venv && . .venv/bin/activate
pip install pretix pytest pytest-django responses -e .
make localecompile
pytest
```

Le style suit le gabarit officiel des plugins pretix : `black`, `isort` et `flake8`.

### Simulateur et billetterie de démonstration

`devtools/fake_mobupay.py` simule l'API Mobupay en local : sessions, page de paiement,
webhooks signés, remboursements, et un mini espace marchand pour rembourser hors de
pretix. Il sert à dérouler le parcours de bout en bout ; il ne fait pas référence sur le
comportement exact de l'API.

```bash
python devtools/fake_mobupay.py      # premier terminal
devtools/demo.sh setup               # pretix local, événement en XPF, billets, TGC
devtools/demo.sh run                 # http://localhost:8347/mobulia/concert/
```

Les identifiants de l'administration sont dans `devtools/.run/admin.txt`.
`python devtools/fake_mobupay.py --no-webhooks` simule des notifications perdues : la
commande se confirme alors au retour du client, ou par `devtools/demo.sh periodic`.

Pour la recette contre l'environnement de test de Mobupay :

```bash
MOBUPAY_API_BASE=https://api.mobupay.nc MOBUPAY_LIVE_KEY= MOBUPAY_TEST_KEY=sk_test_... devtools/demo.sh setup
```

Sans clé de production, l'événement de démonstration passe en mode test. En local, les
webhooks de Mobupay n'atteignent pas votre poste : la commande se confirme au retour sur
la billetterie, ou par `devtools/demo.sh periodic`.

### Traductions

Les chaînes sont en anglais dans le code, la traduction française est complète
(`pretix_mobupay/locale/fr`). `make localegen` met les catalogues à jour, `make
localecompile` les compile.

---

## Assistance

<https://mobupay.nc> · support@mobupay.nc · Licence MIT.
