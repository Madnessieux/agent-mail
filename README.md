# Agent Mail — assistant de tri de mails piloté depuis Discord

**Le problème** : une boîte Gmail qui déborde (pubs, notifications, factures, vrais messages mêlés). L'agent lit chaque nouveau mail, le classe par urgence, propose un dossier, prépare un brouillon de réponse et repère les rendez-vous. Tout arrive sous forme de cartes à boutons dans un salon Discord : un clic pour ranger, garder, supprimer, répondre ou accepter une invitation.

**Autonomie progressive** : au départ, rien ne se fait sans validation. L'agent enregistre chaque décision ; quand la même se répète (même expéditeur, même type de mail, même dossier), il *propose* de la prendre seul. Toute autonomie est listée dans le bilan du soir et annulable. Aucun mail ne part sans confirmation explicite (un seul point d'envoi, qui vérifie que le brouillon n'a pas changé depuis la validation).

**Sécurité** : le contenu des mails est traité comme une donnée non fiable (balises dédiées, aucun outil donné au modèle). Le modèle propose, le code valide : chaque champ renvoyé est borné et vérifié avant usage.

**Stack** : Python 3.12, discord.py (boutons et menus persistants), API Gmail et Google Agenda, API Claude (Haiku pour le tri, Sonnet pour la rédaction), SQLite.

**Lancer les tests** (Gmail, Claude, Discord et Agenda sont simulés, aucune clé nécessaire) :

```bash
pip install -r requirements.txt
PYTHONUTF8=1 python tests/test_mail.py
```

Exemple de résultat (fin de sortie) : `autonomie par dossier OK`, `désinscription OK`, `grand ménage OK`… puis `bot OK`.

Organisation : `mail/pipeline.py` (traitement d'un mail), `mail/llm.py` (appels au modèle et validation), `mail/learn.py` (apprentissage et autonomie), `mail/bot.py` (interface Discord), `mail/gmail_client.py` (Gmail et Agenda). Réglages : copier `.env.example` en `.env`.
