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
