# FINAL PROD.3 — Observation native sur le runtime TEST existant

Base EXACTE du service Render TEST réellement Live : 854ee050c93b53589c6a68aee6f292feb61f20fd.
Nouvelle branche test/final-prod-3-native-capture, indépendante du backend et frontend
candidats certifiés, des branches de production et de la branche TEST historique.

L'ancien Dockerfile.preprod.business n'incluait pas le routeur signé présent
dans main.py. Le runtime réel est preprod_business:create_app ; il verrouille
la DB TEST et interdit les secrets LGD_SIO_ génériques. Ce correctif ajoute
uniquement un observateur signé à cette image TEST. Le nouveau nom de branche
est explicitement accepté par le bootstrap et explicitement refusé par main.py.
Le runtime, le service, la base, le rôle et la vérification TLS restent inchangés.
Le mode capture est refusé avant toute maintenance au démarrage (initialisation
Business/Alex, diagnostics B2/B3/B4). Les modes existants restent intacts si capture off.

## Récepteur sans effet métier

- Défaut off, aucun routeur de capture monté. Seule exception à la protection
  x-lgd-preprod-key : POST sur l'un des chemins EXACTS activés, host TEST exact,
  aucune query/origin. Signature indépendante obligatoire dans tous les cas.
- HMAC SHA256 sur JSON canonique SIO, schema v1, en-têtes non dupliqués,
  secret différent par type. Taille max 256 Kio. Charge et secrets non loggués.
- Exact opt-in TEST URL, ou exact catalogue de certification TEST (1 EUR
  net, abonnement mensuel, contact, tunnel et étape spécifiques), refus du
  catalogue et des URLs LGD PROD. Autres événements authentifiés : ignored,
  aucune trace de contenu. Captured signifie signature et forme/scope
  attendus, pas transaction fournisseur réglée.
- Aucun accès DB, R2, email, IA, quotas, compte, droit ou API fournisseur
  depuis le récepteur ; aucun schéma/table ajouté. Logs Render sur événement
  correspondant : label fixe par type, sans identifiant ou donnée personnelle.
  Pas de journal durable, pas de réconciliation ni d'autorité d'accès ;
  doublon = observation répétée sans effet métier.
- Test ciblé unit/HTTP et extraction du véritable middleware en mémoire :
  16 scénarios PASS dans l'environnement de travail. Pas de Docker/PG ici ;
  ne pas annoncer un build Render vert ni une réception réelle. Les tests de
  la certification commerciale PROD.2 restent inchangés.
- Un flux commercial de compte partagé peut toujours déclencher les anciennes
  destinations PROD en parallèle. Ne PAS créer de vente/paiement/annulation
  réel à 1 EUR ni utiliser de carte test sur un checkout LIVE avant preuve
  d'isolation des autres destinations et accord explicite. Le compte Stripe
  TEST connecté à ChatGPT ne garantit pas la liaison SIO TEST. Un vrai opt-in
  isolé est possible sans paiement seulement sur un tunnel dédié sans
  automatisation vers LGD PROD ; confirmer auparavant son scope.
- Ce récepteur n'atteste pas la date effective d'annulation. Le candidat
  PROD.2 ne reconnaît pas le prix à 1 EUR. Aucune déclaration de certification
  réelle de bout en bout tant que ces preuves n'existent pas.

## Déploiement TEST seulement, sur accord opérationnel

Utiliser le service existant lgd-trial-shield-backend-test, pas un service
neuf ni le backend PROD. Conserver Dockerfile.preprod.business, paramètres et
variables TEST déjà présents. Confirmer Auto-Deploy Off AVANT changement de
branche. Sélectionner la nouvelle branche seulement pour ce service TEST ;
Render peut déclencher un build à la modification. Ne pas changer de base,
les credentials, l'origine frontend, les flags Trial Shield, les paramètres
R2 ni le runtime. Ne pas prendre de branche de production. Mode capture off
pour le premier build ; aucun webhook fournisseur attaché. /health et login
TEST doivent rester opérationnels, contrôler la branche et le SHA Live.

La nouvelle configuration utilise uniquement le préfixe LGD_PREPROD_NATIVE_CAPTURE_.
Pour un premier opt-in sans paiement :

    LGD_PREPROD_NATIVE_CAPTURE_MODE=capture-v1
    LGD_PREPROD_NATIVE_CAPTURE_TRIAL_URL=https://legenerateurdigital.systeme.io/<URL-DU-TUNNEL-ISOLÉ>
    LGD_PREPROD_NATIVE_CAPTURE_SECRET_TRIAL=<secret TEST indépendant, 48-256 caractères URL-safe>

Générer le secret localement, jamais le publier dans GitHub/chat. SIO : un
webhook séparé sur Inscription, URL
https://lgd-trial-shield-backend-test.onrender.com/webhooks/systemeio/proof-test/trial
avec ce secret. Créer inactif si possible ; activer uniquement après mode/health
vérifiés, scope validé, autorisation explicite. Utiliser une identité de test
et un opt-in dédié non relié aux automatisations historiques du tunnel LGD.
Ne pas saisir la valeur placeholder. Ne pas modifier le webhook historique.

Pour une future observation commerciale à 1 EUR, seulement si le parcours
de paiement est véritablement isolé et autorisé, ajouter les trois secrets
SALE, PAYMENT, CANCEL (préfixe ci-dessus) ET FUNNEL_ID, STEP_ID, PRICE_ID,
CONTACT_ID exacts du compte/tunnel expérimental. Un secret indépendant et un
endpoint distinct par kind (sale/payment/cancel). Ne pas réutiliser les IDs
du catalogue LGD ni le secret partagé. Un reçu 200 captured + logs fixes
confirme une signature sur forme/scope attendus seulement. Si l'isolation
du compte ne peut être assurée, ne pas effectuer le paiement.

Arrêt : désactiver UNIQUEMENT les nouveaux webhooks TEST, mettre
LGD_PREPROD_NATIVE_CAPTURE_MODE=off. Revenir au déploiement TEST 854ee05
et branche originale test/ter-4-2-a-trial-expiration si nécessaire, avec
autodeploy off. Aucun changement de PROD ; aucun rollback de DB.

Documentation fournisseur : https://developer.systeme.io/docs/webhooks
