# SB.3 B.9.5 B — Preparation de la migration commerciale, TEST uniquement

Date d'observation : 20 décembre 2026 (Europe/Paris). Compte Systeme.io
actuel, lecture seule. Pas de nouveau tunnel, produit, tarif, contact,
tag, webhook, abonnement, paiement, commission, email ou service Render.
Pas de modification de configuration, pas de requête à LGD PROD, pas
de branche live modifiée, pas de fusion, pas de déploiement.

**Décision : GO de préparation hors ligne ; NO-GO pour raccordement,
activation, migration effective, paiement réel et mise en production.**
La conservation temporaire des flux existants est un choix de continuité,
pas une attestation de sécurité du backend actuellement déployé. Leur
exposition connue impose une migration sécurisée avant toute expérience
sur le compte partagé. Aucun rétablissement des écritures historiques
non authentifiées.

## 1. Références et preuve locale

| Source | Commit exact |
| --- | --- |
| Branche main | c79df01278d4c41094ab68f6c0fc542dbd52fee6 |
| clean-backend-prod (source historique) | dca585a928aa4c92ba96a50dfccb28db6b667f97 |
| B.9.5 A certifiée localement | 9f5c81eccab0ff77ec3fe5e47a2b1a095e21a0bc |
| Arbre B.9.5 A | 91bb9a4812808511e545c995e07ff4db1f213c75 |
| SHA réellement déployé sur Render PROD | Non attesté ; ne pas le déduire d'un nom de branche |

Journal local reçu : certification-locale(10).log, SHA-256
c680b54759774730479fe8e2c9677ff9eb973813efeb99b630d6d31acd5270de.
16/16 contrôles PASS, nettoyage PASS, 336 tests backend, 47 intégrations
historiques PG18, 8 nouveaux scénarios transactionnels PG18.7, 20 tables
protégées inchangées, empreintes avant/après identiques.
Les tests HTTP B.9.5 A montaient les trois routeurs sur une application
FastAPI **de test**, non sur le main.py du serveur réel. Cette distinction
est une condition de non-régression de la migration ; le rapport n'est
pas une preuve de livraison réseau Systeme.io, de paiement Stripe réel
ou de sécurité du code effectivement déployé.

### Inventaire statique des montages

| Source Git lue | /webhooks/systemeio avec/sans slash | /systeme-webhooks/events | /webhooks/systemeio/v2/{kind} |
| --- | --- | --- | --- |
| main | monté | monté | non monté |
| clean-backend-prod | monté | monté | non monté |
| B.9.5 A | non monté | non monté | monté |

B.9.5 A a sécurisé les deux fichiers de route historiques pour leurs
appels directs/tests, mais la configuration de montage de la branche
avait déjà été retirée. Ne jamais supposer que le déploiement de cette
branche conserve l'URL de cinq actions SIO actuelles. Le démarrage de
main.py peut accéder à la base ; ne pas l'importer pour un audit statique.
La route V2 capture seulement, et le module d'application interne
reste protégé/fermé. Aucun des fichiers runtime n'est modifié en B.9.5 B.

## 2. Relecture fournisseur (20 décembre, sans écriture)

- 62 tunnels listés intégralement, deux actifs : LGD et WhiteLabel FR eur.
  27 tarifs listés intégralement, aucun tarif EUR 100 centimes.
  Aucune désignation de tunnel de certification B9 trouvée.
  Les identifiants de tunnel et tarif déjà observés sont figés dans le
  snapshot ; les étapes globales de tous les tunnels ne sont pas
  inventoriées, donc une future création nécessite une nouvelle lecture.
- Tunnel LGD 6294704, opt-in 23758836, commande 22927242, offre 4781000,
  produit numérique 3358202. 60 % affiliation, délai 30 jours, aucun
  coupon/bumps associés. Les trois abonnements actuels restent Essentiel
  3309682 (2900), Pro 3309684 (6700), Ultime 3309687 (9700), EUR par mois,
  durée indéfinie, pas de période d'essai payante dans ces trois tarifs.
  Ne pas inventer un mapping STARTER ni réintégrer des anciens tarifs.
- Lecture des réglages de vente du tunnel ET de l'offre : EUR,
  disableTax=false, paymentMethods=[] au moment de la lecture.
  Le rapport du 18 décembre donnait stripe:card et stripe:ideal.
  Écart de lecture à clarifier dans l'interface, pas preuve d'une
  désactivation réelle. Les captures fournies montraient Stripe et
  PayPal connectés au compte sans identifier le mode de la transaction.
  Aucune correction, sauvegarde ou déconnexion effectuée.
- Moyens EUR disponibles : carte Stripe, iDEAL, Bancontact, Klarna,
  Multibanco, Google Pay, Apple Pay et PayPal. sandbox-payment n'est pas
  proposé par l'API pour ce compte et cette devise. Ne pas forcer.
- Stripe : seul contexte LGD TEST acct_1TOJ29QzGKzqWybW, livemode=false
  confirmé par listing. Ne pas assimiler cette connexion au mode de la
  passerelle effectivement utilisée par Systeme.io.
- Captures utilisateur : un webhook natif actif LGD, V1 sale/cancel,
  destination historique PROD. Ce n'est pas un inventaire natif live :
  identifiants et périmètre de livraison non attestés. Selon la doc,
  la souscription vise un événement du compte et non implicitement un
  tunnel ; une création séparée ne constitue donc pas une isolation.

### Règles et workflows actuels à conserver

| Objet | Déclencheur | Autres actions conservées | Destination webhook actuelle |
| --- | --- | --- | --- |
| [Opt-in](https://systeme.io/dashboard/automation-rules/2226294) | form_subscribed, étape essai | add_tag | historique |
| [Vente](https://systeme.io/dashboard/automation-rules/2226328) | new_sale, étape commande | add_tag | historique |
| [Annulation](https://systeme.io/dashboard/automation-rules/2254502) | sale_canceled, étape commande | send_email | historique |
| [Échec](https://systeme.io/dashboard/automation-rules/2226376) | subscription_payment_failed, étape commande | remove_tag, send_email | historique |
| [Autre opt-in](https://systeme.io/dashboard/automation-rules/572366) | autre étape 5347582 | subscribe_to_campaign, add_tag | aucun |
| Workflow Vente annulée (actif) | sale_canceled OU tag_added cancel_request (2010931) | remove_tag, send_email | historique |
| Workflow Trial LGD (inactif) | non réactivé | non lu en détail | aucun nouveau raccordement |

Toutes les quatre règles webhook et l'action du workflow actif pointent
sur la même URL /webhooks/systemeio/ de l'hôte commercial. Une sixième
source, le webhook natif observé V1 vente/annulation, peut recouvrir des
événements déjà envoyés par les automatismes. Les deux chemins
d'annulation automatique contiennent un envoi du même email ; cela peut
dupliquer l'avis si les deux déclencheurs s'exécutent, sans preuve de
livraison double. Ne pas effacer de règle ni de tag : décider ultérieurement
quelle source est responsable de chaque notification et préserver les
effets non commerciaux sans les dupliquer. Le tag cancel_request signifie
une demande, pas une preuve d'arrêt effectif de facturation.

Les automatismes "Appeler un webhook" et les abonnements webhooks natifs
sont des mécanismes distincts. Aucune preuve d'une signature native sur
les actions classiques ci-dessus. Il est donc interdit de réintroduire
les écritures des entrées historiques sur la seule foi d'un payload,
d'un email, d'un tag ou d'une URL secrète.

## 3. Contrat de continuité des parcours légitimes (cible, non activée)

| Parcours à maintenir | Notice de référence à capturer | Preuve avant application | Contrat à certifier |
| --- | --- | --- | --- |
| Essai 7 jours sans CB | CONTACT_OPT_IN | source opt-in exacte, contact, identité et instant d'opt-in vérifiés indépendamment | une invitation pending existante ou nouvelle, Trial Shield, durée originelle conservée ; aucun renouvellement par rejeu |
| Nouvelle vente | SALE_NEW | tunnel, étape, prix, client, commande/item cohérents | reçu uniquement ; aucun plan ni quota sur la vente seule |
| Paiement initial | SUBSCRIPTION_PAYMENT_SUCCESSFUL | paiement, facture, période et liaison fournisseur immuables | nouveau pending vérifié ou compte existant ; préserver patrimoine, éviter double invitation/activation |
| Renouvellement | SUBSCRIPTION_PAYMENT_SUCCESSFUL | lien subscription/item/customer et nouvelle période réellement payée | reset mensuel une fois par nouvelle période, jamais pour baseline/rejeu ; cap journalier selon règle existante |
| Échec de paiement | SUBSCRIPTION_PAYMENT_FAILED | abonnement lié et état de paiement réel | notice/revue, aucun crédit ni reset, aucune annulation déduite |
| Demande de désabonnement | Action utilisateur authentifiée | demande et liaison de l'abonnement | demande enregistrée, aucun changement local automatique |
| Annulation effective | SALE_CANCELED | preuve d'annulation et date effective vérifiées | annulation au terme autorisé, une fois, préserver historique/patrimoine |
| Diagnostic admin | Admin authentifié | diagnostic, jamais preuve fournisseur | REVIEW uniquement, sans mutation |

Une source native CONTACT_OPT_IN donne notamment le contact et son
sourceURL ; registeredAt correspond à la création du contact, pas
nécessairement à l'opt-in courant. Une URL connue et une création de
contact ne suffisent donc pas à établir une nouvelle période de 7 jours.
Les messages de vente et d'annulation ont des structures proches : le
header d'événement n'est pas couvert par le HMAC du corps. Exiger une
clé indépendante par type, la souscription attendue et un événement
cohérent. Ne pas transposer les schémas V2 de vente observés dans l'UI
sans adaptation et test réel documenté.

La notification de paiement réussi couvre des paiements initiaux et des
renouvellements, sans certifier à elle seule une facture, une période
Stripe ou le mode TEST. payment.id est un ID SIO, pas un ID Stripe.
Net, taxe et total appartiennent au paiement entier, pas à chaque item ;
la taxe PROD reste inchangée. Le contrôle actuel B.9.5 A met à l'écart
les montants sous le prix de liste et le moteur interne vérifie le
montant attendu : avant migration prévoir la politique fiscale/
remises/proratas approuvée avec preuve de facture, jamais une tolérance
qui permettrait à 1 EUR d'accorder un plan LGD. Les événements d'échec
ne portent pas d'identifiant de tentative du processeur ; la livraison
HTTP n'identifie pas une tentative bancaire. Pas de réinitialisation
sur échec, ni rapprochement par simple proximité email/date/prix.

### Réutiliser les mécanismes existants, sans les activer

- services/systemeio_signed_event_service.py : réception V2 et journal
  pseudonymisé, verrou item, unicité type/message/business_key/digest.
- services/systemeio_billing_service.py : application interne seulement,
  reçu signé + association, période explicitement fournie, preuve de
  rapprochement tenue par l'appelant, distinction baseline vs renewal.
- services/systemeio_access_service.py : provision_trial/provision_paid,
  verrou, réservations, invitation existante, conversion essai,
  outbox. /auth/activation doit conserver validité/expiration et
  protections Trial Shield, pas de nouvelle activation forcée.
- scripts/preprod/commercial_cycle.py : runner de fixtures CI jetables
  (adresses .invalid), **pas** un adaptateur de preuve fournisseur.
  Une référence reconciliation_ref non vide et les fixtures synthétiques
  ne sont pas une preuve de rapprochement réel.
- B.9.2 : service physiquement isolé de capture à 1 EUR (quatre clés et
  souscriptions distinctes) ; B.9.3 : lecteur SELECT/TLS et Stripe TEST
  GET-only, toujours review/link unverified/rights disabled.
  Aucun de ces services ne peut devenir une source d'autorité LGD.
- La future prise en charge STARTER et offres historiques doit être
  spécifiée et testée séparément si elles sont encore vendues.

## 4. Migration progressive et réversible (aucun changement appliqué)

1. **Avant création d'un objet test**, vérifier SHA réellement en
   production via console Render (sans interroger les entrées webhooks),
   montages et historique de déploiement ; inventorier tous les webhooks
   natifs, évènements, versions, IDs souscription, destinations, slots,
   état des livraisons. Confirmer l'état de la passerelle commerciale
   sans sauvegarde. Attester les données historiques des contacts/
   abonnements/activations et quotas via export ou lecture autorisée de
   métadonnées, sans copie de données clients dans TEST.
2. Préparer sur une branche TEST séparée une intake native autorisée par
   événement, clé distincte + ID de souscription attendu, schema V1,
   HMAC normalisé, contrôle de taille/JSON/ambiguïté et de scope.
   Pour une entrée classique non signée, seule une notification sans
   autorité pourrait être envisagée (si réception isolée et bornée).
   Une source indépendante authentifiée doit confirmer les faits ; si
   aucun mécanisme n'est exposé par le fournisseur, ne pas appliquer
   d'événement et garder le parcours en revue. Prévoir une voie de support
   vérifiée pendant la revue, pas une dérogation par email/tag.
3. Construire/pin les images TEST, base PG18 jetable, capture en veille
   puis shadow avec **fixtures synthétiques** des parcours legitimes et
   des cas d'abus. Pas de duplication des webhooks du compte partagé
   vers TEST : le service natif distribue au compte entier et le journal
   de capture ne remplace pas l'isolation source. Une fois la preuve de
   routage fournisseur obtenue seulement, demander un GO distinct
   avant les événements authentiques du tunnel expérimental.
4. Avant toute future migration PROD, comparer l'état des abonnements
   et des invitations historiques : utilisateurs existants, essais
   en cours/expirés, pending trial/paid, token valide/utilisé/expiré,
   plan réel, liaison commande/item/subscription, override, période
   de quota et consommation. Une activation legacy paid n'a pas
   forcément de réservation gérée ; activer internal globalement peut
   bloquer un ancien token. Migrer/attester individuellement les
   invitations encore légitimes en conservant expiration et période,
   sans fabriquer une nouvelle liaison ou réinitialiser les quotas.
   Les identités ambiguës et les événements sans preuve restent REVIEW.
5. Conception double observation **sans double application** :
   un writer d'autorité à la fois, journal idempotent, clé métier
   paiement unique et lien de souscription/period ; la signature
   seule ne suffit pas. Distinguer capture (2xx sur événement
   authentique hors scope ignoré, ou reçu durablement) de décision
   de droits. Pour erreurs de stockage avant commit, traiter
   explicitement l'indisponibilité et ne jamais acquitter un reçu
   manquant comme traité. Mesurer livraisons, retard, doublons,
   REVIEW, files et outbox, avec seuils de rollback validés avant
   l'intervention ; SIO peut réessayer pendant plusieurs jours et
   désactiver une souscription si la qualité de livraison chute.
   Ne journaliser ni clés, email brut, données CB, signature, corps
   de webhooks ou credentials.
6. Prévoir l'unique propriétaire de la mutation des droits et, pour
   les emails/tags, le propriétaire unique de chaque effet. Envoi
   via outbox après commit, identifiant stable et revue en cas
   d'incertitude d'envoi : ne pas promettre exactement-once du
   fournisseur mail sans preuve. Préserver les règles de tag/email/
   campagne nécessaires et les commissions historiques au passage ;
   aucun changement de catalogue LGD ni de prix à cette phase.
7. En phase ultérieure, GO séparés pour provisionnement inerte, tests
   synthétiques, éventuelle migration PROD et activation d'un tunnel
   réellement TEST. Sauvegarde/restauration vérifiée, baseline de
   droits/quotas, plan de reprise, canari contrôlé et réconciliation
   avant ouverture. Ne jamais renvoyer les POST vers une entrée
   non authentifiée à titre de rollback. Arrêt des écritures
   automatiques, capture/revue sécurisées et conservation des reçus
   à rejouer après résolution ; aucun replay aveugle ou reset global.
   Ne pas restaurer une base entière sur des écritures clients
   concurrentes : plan de restauration/restauration logique à répéter
   en TEST. Si continuité ou rollback sûr non certifiés, pas de cutover.

Matrice de futur test de bout en bout : essai 7 jours (nouveau, duplicata,
ancien compte, expiré, multi-identité et Turnstile), activation token
ancien/nouveau, preuve initiale/renouvellement/baseline, paiement reçu
avant vente, vente sans paiement, annulation demandée puis effective,
annulation concurrente à paiement, échéance en timezone UTC, absence
de preuve, remise/taxe/prorata/refund, out-of-order, rejeu, conflit
même ID, faux header/HMAC, produit étranger/mixte et 1 EUR, migration
des bindings et invitations historiques, réconciliation sans reset,
rollback transaction/outbox, préservation de l'intégralité des droits,
quotas et patrimoine Business, affiliation et workflows non modifiés,
non-régression backend/frontend/activation navigateur. Ces futures
preuves ne sont pas acquises par la seule certification B.9.5 A.

## 5. Tunnel expérimental 1 EUR, compte actuel

La fiche hors ligne reprend le catalogue expérimental B.9.4 A TER sans
réutiliser aucun ID existant : nouveau tunnel inactif, nouvelle étape,
offre, produit fictif sans accès, tarif mensuel EUR 100 centimes,
aucun essai, commission 0, aucune ressource, coupon, bump, tag,
campagne, workflow, email d'activation, domaine/tracking/tunnel
public ni moyen de paiement. Aucun identifiant attribué. Les objets
doivent pouvoir rester sans paiement ni exposition avant activation.
Ne rien créer tant que l'inactivité et l'absence de livraison
commerciale exposée ne sont pas attestées.

**Bloquants fournisseurs** : mode Stripe TEST prouvé pour CE tunnel sans
changer la passerelle LGD ; possibilité d'isoler les notifications des
deux côtés (le webhook PROD ne doit pas recevoir un événement
expérimental, le service TEST ne doit pas recevoir les données de
clients réels) ; lien stable SIO payment.id vers charge/intent/invoice
Stripe authentifié, pas éditable manuellement ; schéma/version,
identités et livraison constatées. Si le fournisseur ne propose pas
ce cloisonnement au niveau tunnel, rester sur deux certifications
séparées hors transaction, ou étudier un espace SIO réellement
isolé avec accord utilisateur. Une vente LIVE à 1 EUR suivie d'un
remboursement n'est pas un sandbox et reste interdite dans ce protocole.

Brouillon de demande au support (ne pas envoyer automatiquement) :

> Bonjour, nous utilisons déjà un tunnel commercial Systeme.io avec
> une passerelle Stripe connectée. Est-il possible, dans le même compte,
> de créer un second tunnel de test sans changer le rattachement Stripe
> des tunnels actifs et de l'associer explicitement à un sandbox Stripe ?
> Peut-on filtrer les webhooks natifs par tunnel, y compris les
> paiements/renouvellements et annulations, de façon à empêcher les
> événements TEST d'atteindre la destination PROD et inversement ?
> Les objets/abonnements webhook peuvent-ils rester inactifs à la
> création ? Quelle information authentifiée permet de relier de façon
> immuable le payment.id SIO à l'objet Stripe correspondant, ainsi que
> la période payée, le mode et la date effective d'annulation ?
> Pour l'opt-in, existe-t-il une preuve authentifiée de l'instant et
> de l'étape de souscription au formulaire, distincte de la création
> du contact ? Nos réglages de vente lus par API remontent une liste
> paymentMethods vide : comment l'interpréter sans changer la connexion ?
> Merci de confirmer les capacités de configuration (aucune clé secrète
> ni donnée client ne sera envoyée par email).

Démarrage Render futur : services dédiés B.9.2 capture et B.9.3 inspect,
Auto-Deploy Off, base vide PG18 unique, deux rôles séparés append-only et
SELECT, TLS verify-full, identité Render officielle et SHA vérifié,
aucune variable d'environnement PROD, IA, Resend, R2 ou JWT partagé.
Capture off / lecture désactivée avant attestations. Ne pas utiliser
un compte partagé comme preuve de LGD_B9_SCOPE isolé.

## 6. Livraison TEST : contrôle préparatoire hors ligne

Nouveaux fichiers uniquement :
- docs/sb3-b9-5-b-migration-snapshot.json : métadonnées métier non
  personnelles, observations et blocages figés, aucun secret.
- scripts/preprod/sb3_b95_b_migration_preflight.py : compare empreinte
  de snapshot et blob exact main.py, examine les montages par AST sans
  importer le serveur, restitue huit contrats de continuité et raisons
  de NO-GO. Aucune logique d'activation ou d'acceptation d'assertion de
  preuve externe. Toute modification du snapshot nécessite une nouvelle
  revue. Les checks sont une aide préparatoire, pas un contrôle de
  sécurité appelable par une route publique.
- tests/test_sb3_b95_b_migration_preflight.py : 13 tests sans base,
  réseau ou fournisseur ; validation du snapshot et des montages,
  collision d'identité, draft inerte, assertions de preuve fabriquées,
  dérive et JSON invalide, impossibilité de passer un ordre d'activation.

Commandes hors ligne à la racine du dépôt, sur les octets Git exacts :
```
python -m unittest discover -s tests -p test_sb3_b95_b_migration_preflight.py -v
python scripts/preprod/sb3_b95_b_migration_preflight.py
```
Le premier doit passer 13/13 ; le second doit **intentionnellement**
sortir avec le code 2 et decision=NO_GO_ACTIVATION, rights=disabled.
Le script ne permet aucune activation même si des assertions sont
falsifiées. Vérifier la sortie attendue, ne pas interpréter le code 2
comme une erreur applicative à contourner. Ne pas l'utiliser comme
autorisation au moment d'une phase suivante.

Tous les fichiers d'exécution existants, Dockerfiles, schémas SQL,
workflows Actions et branches historiques restent inchangés. Nouveau
contrôle unitaire 13/13 exécuté dans le workspace ; pas de Docker,
PG18 ni de nouvelles preuves de prestataire pour ce commit. Répéter
la certification locale du socle (336+13 tests backend attendus)
lors d'un GO TEST dédié. Aucune donnée personnelle dans le snapshot.

### Documentation publique consultée

- https://developer.systeme.io/docs/webhooks
- https://developer.systeme.io/docs/webhooks-events
- https://developer.systeme.io/docs/webhooks-events-new-sale
- https://developer.systeme.io/docs/webhooks-events-sale-canceled
- https://developer.systeme.io/docs/subscription_payment_successful
- https://developer.systeme.io/docs/subscription_payment_failed
- https://docs.stripe.com/testing
- https://help.systeme.io/article/225-how-to-connect-your-stripe-account-to-systeme-io
