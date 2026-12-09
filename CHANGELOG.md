# Changelog — pretix-mobupay

Le versionnage suit [SemVer](https://semver.org/lang/fr/).

## 1.0.0 — non publiée

Première version. Recette faite le 2026-10-20 contre l'environnement de test de
Mobupay (pretix 2026.8) : création de session, page hébergée, retour (`status=success`),
relecture du paiement, remboursement partiel (`completed`). Parcours complets, refus de
carte, webhook perdu et remboursement depuis l'espace marchand vérifiés avec le
simulateur local ; tests automatisés sur pretix 2026.6 et 2026.8.

- Mode de paiement Mobupay pour **pretix 2026.6 et suivantes** : page de paiement
  hébergée (redirection), cartes en XPF et en EUR.
- Deux clés, une par environnement : la clé `sk_test_` sert aux commandes passées en mode
  test de pretix, la clé `sk_live_` aux commandes réelles. Une clé saisie dans le mauvais
  champ est refusée.
- Le secret de signature des webhooks est récupéré automatiquement à l'enregistrement, et
  redemandé si Mobupay l'a fait tourner (au plus une fois toutes les dix minutes).
  Bouton « Vérifier la connexion ».
- Confirmation par **webhook signé** (V2 anti-rejeu, repli V1), et reprise au retour du
  client puis par la tâche périodique de pretix : un paiement encaissé ne laisse jamais
  une commande en attente.
- Une page de paiement encore ouverte est reprise plutôt que doublée ; un second paiement
  réglé malgré tout est enregistré à part, prêt à être remboursé.
- Remboursement total ou partiel depuis pretix ; un remboursement fait depuis l'espace
  marchand Mobupay apparaît dans pretix.
- Détail de la commande (billets regroupés, taxes par ligne, frais) et coordonnées du
  client transmis par défaut ; aucun détail sur un paiement partiel.
- Choix exclusif de qui établit les factures, pretix ou Mobupay : jamais deux factures
  pour une vente.
- Widget pretix : la page de paiement s'ouvre hors du cadre.
- Traduction française complète.
- `transit` est traité comme un paiement encaissé (fonds en route vers le marchand),
  comme dans les SDK Flutter, Saleor et Sylius.

Durcissement après une relecture indépendante du code (2026-10-20) :

- La base de l'API Mobupay est un réglage de l'instance (`pretix.cfg`, section
  `[mobupay]`), plus de l'événement : un membre d'équipe autorisé à modifier les modes de
  paiement pouvait sinon envoyer les clés enregistrées vers son propre serveur.
- Le secret de signature et le résultat de vérification sont liés à la clé qui les a
  obtenus : un formulaire de réglages rejeté ne peut plus laisser derrière lui un secret
  permettant de forger des webhooks.
- Un paiement que pretix a annulé (relance, commande modifiée) est encore relu tant que
  sa page Mobupay peut être réglée : un paiement fait dans un ancien onglet n'est plus
  perdu.
- Une nouvelle session n'écrase plus un paiement confirmé entre-temps.
- Un remboursement dont Mobupay n'a pas confirmé l'issue (délai, erreur serveur) reste à
  faire au lieu d'échouer, ce qui évitait un double remboursement ; son webhook le
  conclut. Un statut de remboursement inconnu ne vaut plus remboursement fait.
- Un remboursement annoncé avant la capture est rejoué (503) au lieu d'être perdu ; un
  paiement relu « remboursé en partie » est confirmé, « remboursé en totalité » est clos.
- Webhook : redemande du secret réservée aux paiements connus, 503 quand elle est
  impossible ; requêtes forgées qui provoquaient une erreur 500 (signature non ASCII,
  JSON trop imbriqué, numéro démesuré) désormais refusées.
- Reprise périodique dans une tâche Celery, bornée (une minute, arrêt si Mobupay ne
  répond plus) et tournante.
- Textes corrigés : motif réel d'un refus de facturation, commande non validée sans
  prétendre à un produit épuisé.

Repris de la version d'Elias (@Eli0uce), après comparaison des deux implémentations
(2026-10-20) :

- Langue de la page de paiement transmise à Mobupay (`languageCode`) : français pour une
  commande en français, anglais pour toutes les autres. Vérifié dans l'environnement de
  test : seuls les champs de carte suivent la langue, et un code inconnu fait échouer la
  création de la session (502), d'où les deux seules valeurs envoyées.
- Checklist de recette avant la mise en ligne, dans le README.

Mode plateforme, pour une instance pretix mutualisée (2026-10) :

- Un seul compte Mobupay pour toute l'instance : clés `api_key_live` / `api_key_test`
  dans la section `[mobupay]` de `pretix.cfg` (ou `PRETIX_MOBUPAY_API_KEY_LIVE` /
  `_TEST`). Les organisateurs ne saisissent ni ne voient plus aucune clé.
- Une boutique Mobupay par organisateur, surchargeable par événement, attribuée par un
  administrateur de l'instance : page « Boutiques Mobupay » (session administrateur) ou
  commande `mobupay_store`. Chaque changement est journalisé.
- Jamais de repli sur la boutique par défaut du compte : sans boutique attribuée, Mobupay
  n'est pas proposé (et pretix le signale avant la mise en ligne) ; une session ouverte
  sur une autre boutique que celle attendue fait échouer le paiement sans rediriger le
  client.
- Simulateur : la boutique est renvoyée dans les sessions, paiements et webhooks.
