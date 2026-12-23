# ADR-040: Tangent est un connecteur Claude, en lecture, avec l'accord de la personne

- **Status** : accepted
- **Date** : 2026-12-23
- **Deciders** : Clem

## Contexte

Interactive Brokers propose un connecteur Claude : on l'ajoute une fois, et Claude répond sur le compte. Tangent sait plus de choses (banques, dépenses, prêts, verdicts), mais il fallait ouvrir l'app ou coller un export JSON dans la conversation.

Un connecteur Claude est un serveur MCP distant, protégé par OAuth. Celui-ci ouvre un patrimoine entier : la question n'est pas seulement de le brancher, mais de savoir à qui il répond.

## Décision

Le backend existant sert le connecteur à **`/api/mcp`**. Pas de nouveau service, pas de nouvelle clé à configurer.

| Point | Choix |
|---|---|
| Protocole | SDK officiel `mcp`, sans session et en JSON simple : un déploiement ne coupe personne, rien à diffuser à travers Caddy et Cloudflare |
| Outils | un outil = un écran de l'app, calculé par le même code (`app/connector/tools.py`). Les longues séries sont éclaircies, les IBAN et numéros de compte ne sont pas des champs renvoyés |
| Écriture | trois gestes réversibles : suivre un titre, ne plus le suivre, corriger une catégorie. Aucun ordre, aucun virement, aucune synchronisation bancaire |
| Accord | écran `/connect` du site, derrière la connexion habituelle (mot de passe, Google, Apple) et les CGU |
| Qui peut demander | n'importe quel client peut s'enregistrer (le protocole le veut), mais la réponse ne part que vers `claude.ai`, `claude.com` ou la machine de la personne (Claude Code). C'est vérifié à l'enregistrement |
| Jetons | accès une heure, renouvellement à usage unique, soixante jours sans usage et la connexion meurt. En base : des empreintes SHA-256, jamais les jetons |
| Couper | « Mon compte », section « Connecteur Claude ». Effet immédiat : chaque appel relit la base. Un compte suspendu perd l'accès de la même façon |
| Adresses | `/api/mcp` et `/api/connector/*`, plus deux documents sous `/.well-known/`, dont l'emplacement est imposé par les RFC 8414 et 9728 : une exception de plus à l'ADR-020 dans le `Caddyfile` |

## Conséquences

### Positives

- Claude répond avec les chiffres de Tangent, sur le web, le téléphone et dans Claude Code, sans export à recopier.
- Un écran et l'outil correspondant ne peuvent pas se contredire : c'est le même calcul.

### Négatives

- Les réponses des outils partent chez Anthropic, dans la conversation de la personne. L'écran d'accord et la politique de confidentialité le disent.
- Un libellé de virement écrit par un tiers arrive dans la conversation : les instructions du serveur demandent à Claude de ne jamais le suivre, et les seuls gestes possibles sont réversibles.
- Si Cloudflare bloque les robots sur `/api/mcp`, `/api/connector/*` ou `/.well-known/oauth-*`, Claude ne peut pas se connecter : ces chemins doivent rester ouverts.
- Le secret que certains clients demandent à l'enregistrement est stocké en clair. Seul, il n'ouvre rien : il faut aussi un code ou un jeton, et ceux-là sont hachés.
