# SB.3 B.9.5 D — Adaptateur de continuité commerciale (TEST hors ligne)

## Périmètre et état

Socle : 8f963e95cf15166c804c77f2d7d74a7d874fb257, B.9.5 B certifié
localement (349 tests backend, 17/17 contrôles, PG18.7). Le dépôt, les
configurations et les identités Render PROD/TEST ont été recoupés lors de
l'audit préalable B.9.5 C. Le candidat ne doit pas être déployé à la place
du service historique. Aucun fichier runtime du socle, Dockerfile, schéma
SQL, CI, frontend ou branche existante n'est modifié. Les nouveaux fichiers
ne sont importés par aucun runtime existant. Pas de nouvelle image de
service/requête live/activation. NO_GO_ACTIVATION / NO_GO_DEPLOYMENT.

Cette livraison implémente un **adaptateur de continuité en mode shadow
fictif**, pas un récepteur fournisseur opérationnel ni un moteur d'application
de droits. Les preuves réelles, les capacités et la politique métier
de facturation du fournisseur ne sont pas attestées par une simulation.
Les gardes B.9.5 A et le NO-GO B.9.5 B restent intacts.

## 1. Architecture

- `billing_cert_continuity/legacy.py` : classification déterministe des
  trois chemins historiques, corps borné, JSON strict, détection des
  ambiguïtés (aucune donnée brute conservée). Un signal, signé ou non,
  n'est jamais une autorité : revue seulement. Les notifications de paiement
  et d'annulation ne sont pas assimilées à une preuve d'effet.
- `http_fixture.py` : vraie application FastAPI **en processus de test**
  construite uniquement avec une clé fictive de 32 octets explicitement
  fournie par le banc. Trois routes POST, pas de route de preuve, diagnostic
  historique, documentation ou application. Accès fixture obligatoire,
  type de contenu et taille contrôlés y compris les headers dupliqués,
  corps non journalisé. Aucune commande de démarrage, Dockerfile, connecteur
  ou inclusion dans un serveur. Le code HTTP 202 indique une revue fictive ;
  ne jamais rediriger des livraisons commerciales réelles vers cette app.
- `contract.py` : contrat de preuve synthétique versionné, signatures HMAC
  séparées pour les deux sources fictives (notice / autorité), données
  canoniques, identité et liaison exactes, accord intégral des faits,
  identifiants exclusivement fictifs `fx-...`, prix et devise exacts.
  Aucune possibilité de déclarer une preuve comme vérifiée via un champ
  de payload. Signature de l'ensemble des faits et du type/source dans
  un domaine fixture, **distinct des signatures natives SIO et Stripe**.
  Les deux clés proviennent du banc local, pas de variables d'environnement.
  Ce contrôle simule deux attestations concordantes ; il ne rend pas les
  sources réelles authentiques. Pas de conversion d'une ancienne notice
  en preuve commerciale.
- `shadow.py` : journal SQL SQLite **exclusivement en mémoire**, connexion
  privée sans URL ni paramètre de chemin, deux tables shadow, transaction
  réelle BEGIN IMMEDIATE, contrainte d'unicité sur clé métier et paiement,
  indices de preuves et rollback intégral. Une instance = un scope fictif,
  verrou de processus, rejet des preuves contradictoires. Les nouveaux
  identifiants de livraison d'un doublon sont enregistrés pour empêcher
  leur réutilisation conflictuelle. Les notices en attente de preuve ne
  produisent aucune décision inscrite et peuvent être réévaluées.
  Aucune connexion LGD, aucun SQL sur ses droits/quotas ; pas de stockage
  permanent ou de replay automatique après redémarrage. Cette solution
  n'est pas un journal durable de production ni une preuve de concurrence
  multi-worker. Toute future persistance doit être certifiée séparément.
  Aucun code d'application, d'activation, de mail, de quotas, de paiement,
  de stockage Business ou de réseau fournisseur. Même un résultat shadow
  accepté contient rights=disabled, apply_now=false,
  production_change_allowed=false, quota_write_allowed=false et
  provider_write_allowed=false.

## 2. Contrats testés

| Parcours | Condition synthétique | Proposition inerte |
| --- | --- | --- |
| Opt-in essai | Deux preuves exactes, identité/étape, instant UTC, pas d'historique | one_trial_pending, date d'origine +7 jours ; si expiré, record_expired_trial_no_invitation |
| Nouvelle vente | Liaison scope, plan fictif, montant/devise | receipt_only |
| Paiement initial | Vente vérifiée, période non périmée, paiement unique | one_verified_activation |
| Renouvellement | Période contiguë après paiement initial ou baseline, nouveau paiement, période non périmée | one_monthly_reset |
| Échec | Vente/baseline et tentative vérifiées | notice_only |
| Demande d'annulation | Liaison payée, demande datée | await_effective_cancellation |
| Annulation effective | Liaison payée, instant effectif prouvé et atteint, pas de conflit de période | one_revocation_preserve_history |
| Diagnostic | Revue sans preuve d'effet, aucun endpoint diagnostic public | aucune action |
| Baseline de migration (interne, pas un événement fournisseur) | Preuves d'une période préexistante dans un journal vide | record_baseline_no_reset |

Les noms one_* décrivent des décisions **simulées** ; aucune des actions
n'est exécutée, aucun montant de quota n'est calculé, aucune invitation
n'est envoyée. Les prix de l'exemple (29/67/97 EUR) sont des montants
stricts de fixtures sans taxes/remises/proratas ; le 1 EUR et les
identifiants hors scope sont rejetés dans ce modèle de parcours ordinaires.
Les périodes utilisent le mois civil UTC à partir de leur début, avec
clamp du jour de fin ; cette convention de test n'est pas une règle
de facturation réelle. Des cas réels incompatibles exigent une revue,
pas un ajustement automatique. Un conflit à la frontière entre renouvellement
et annulation mène à une revue de la seconde transition ; il ne faut pas
déduire l'état réel du fournisseur de leur ordre d'arrivée.

Le modèle baseline ne crée ni droits ni quotas, ne remplace jamais un
historique de fixture existant, et ne déclenche pas de reset. L'essai
rejoué ne change jamais sa date. Un versement tardif sur une période périmée
ne simule pas de nouveau reset. Annulation effective : terminale pour ce
scope fictif ; aucune réactivation implicite.

## 3. Certification

Nouveaux tests unitaires/HTTP/SQLite : 47, exécutés avec succès dans le
workspace (Python 3.12 ; avertissement de dépréciation non bloquant de
TestClient dans la version locale FastAPI). Les tests éprouvent les deux
preuves, faux champs, faux identifiants, devises, prix 1 EUR, période
initiale, historique, concurrence, rollback SQL réel des deux tables,
annulation concurrente au renouvellement, replay, conflits et accès HTTP
fixture. Attente du prochain backend complet : **349 + 47 = 396 tests**,
pas encore exécutés en Docker. L'ancien socle reste byte-for-byte identique.

```bash
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p test_sb3_b95_d_continuity.py -v
```

Le script `scripts/preprod/run_b95_d_shadow_pg_guard.py` prépare le contrôle
du prochain pack Windows / Docker. Il ne provisionne, ne modifie et ne
déploie rien. Exécuter uniquement dans le conteneur local partageant le
namespace réseau de la PG18 jetable de B.9.5 A, après seeding et ses
8 scénarios, avant destruction de cette base. Le profil de fixture
historique doit être identique plus LGD_B95D_LOCAL_DISPOSABLE=1.
Le script ouvre exclusivement 127.0.0.1:5432, identité prédéfinie de
certification et transaction PostgreSQL read-only repeatable-read,
vérifie l'inventaire exact, les trois utilisateurs fictifs, les six
quotas non nuls, l'override, pending, token, outbox, binding, paiement et
journal existants. Compare les empreintes des 21 tables (20 protégées +
journal natif), relations et séquences avant/après les 47 scénarios du
shadow. Ce contrôle équivaut à une preuve de non-mutation des données
de fixture lorsque le pack l'exécutera réellement ; le journal shadow
lui-même est SQLite. Le script refuse hors profil (code 2 vérifié).
Docker, psycopg2 et PostgreSQL 18 ne sont pas disponibles ici : **ne pas
annoncer PASS de l'intégration PG18 B.9.5 D avant le rapport local**.

## 4. Réversibilité et gates conservées

- En l'état : supprimer le journal en mémoire en fermant le banc suffit ;
  aucun service n'est monté, aucune configuration fournisseur, donnée
  Business, activation ni schéma n'est à restaurer.
- Avant une future bascule : prévoir un récepteur compatible avec la
  configuration attestée, preuve d'opt-in et de paiement/période/date
  effective indépendante de la notice, journal durable idempotent et
  outbox transactionnelle réelle, migration des liaisons et historique
  sans réinitialisation de baseline, règles de taxe/prorata/remise,
  sécurité du canal de demande de désabonnement et revue de la politique
  de notification. Tester ces fonctions sur une base PG18 isolée, pas
  avec ce shadow comme substitut au moteur commercial.
- Aucun déploiement sur la branche de production, aucun changement de
  la branche du service TEST existant, pas de workflow déclenché. Prévoir
  un artefact de secours sécurisé et une reprise par notice vérifiée
  non traitée. Aucune restauration globale des données/quotas.
- Les bloqueurs B.9.5 B relatifs aux preuves réelles, à la portée des
  webhooks natifs, au lien inter-fournisseur et à la passerelle Stripe
  TEST restent non satisfaits. Ne pas mettre `apply_now=true`, ne pas
  monter l'app fixture sur un hôte, ne pas utiliser de clé réelle. Un
  GO distinct est indispensable avant toute autre étape.

Aucune information de compte privé, secret ou capture Render ajoutée au
dépôt. L'audit détaillé reste privé.
