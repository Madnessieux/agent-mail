"""Réglages lus dans le fichier .env (à la racine du serveur)."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _list(name: str) -> list[str]:
    return [x.strip().lower() for x in os.getenv(name, "").split(",") if x.strip()]


# --- Gmail ---
MY_EMAIL = os.getenv("MY_EMAIL", "").strip().lower()
MY_NAME = os.getenv("MY_NAME", "").strip()
GMAIL_TOKEN_FILE = ROOT / os.getenv("GMAIL_TOKEN_FILE", "secrets/token.json")
POLL_SECONDS = max(30, _int("POLL_SECONDS", 120))
MAX_PER_RUN = max(1, _int("MAX_PER_RUN", 20))
BODY_MAX_CHARS = 6000
# Signature ajoutée aux brouillons (sauf famille). « \n » = retour à la ligne, **gras**, *italique*.
SIGNATURE = os.getenv("SIGNATURE", "").strip()
while SIGNATURE.upper().startswith("SIGNATURE="):  # « SIGNATURE=SIGNATURE=… » recopié par erreur
    SIGNATURE = SIGNATURE[len("SIGNATURE="):].strip()
SIGNATURE = SIGNATURE.replace("\\n", "\n")
# Toujours retenir, même si le pré-filtre les écarterait : adresses, domaines ou mots de l'objet.
ALWAYS_KEEP_SENDERS = _list("ALWAYS_KEEP_SENDERS")
ALWAYS_KEEP_SUBJECT_WORDS = _list("ALWAYS_KEEP_SUBJECT_WORDS")
# Tutoiement sans formule ni signature.
FAMILY_EMAILS = _list("FAMILY_EMAILS")
# Lien https vers la page /outlook du Worker Cloudflare (bouton « Outlook » sous chaque mail). Vide = liens Gmail web.
OUTLOOK_LINK = os.getenv("OUTLOOK_LINK", "").strip()
# Ouverture personnalisée : « clé=Ouverture » séparés par « ; ». Clé = adresse, @domaine ou nom affiché.
# Ces contacts sont traités comme la famille (tutoiement, pas de signature). Ex. : Marc Durand=Salut Papa
GREETINGS = [
    (k.strip(), v.strip()) for k, v in
    (e.split("=", 1) for e in os.getenv("GREETINGS", "").split(";") if "=" in e)
    if k.strip() and v.strip()
]
# Nettoyage : un mail traité disparaît du salon après N heures (0 = jamais).
CLEANUP_HOURS = max(0, _int("CLEANUP_HOURS", 24))
# Relances quotidiennes : heure, et délai (jours) avant de signaler un mail sans réponse.
FOLLOWUP_HOUR = _int("FOLLOWUP_HOUR", 8)
FOLLOWUP_DAYS = max(1, _int("FOLLOWUP_DAYS", 3))
# Bilan du soir (coûts + mails écartés) : heure et minute.
REPORT_TIME = os.getenv("REPORT_TIME", "22:59").strip()
# Taille max d'une pièce jointe affichée dans Discord (Mo). Limite Discord : 10 Mo sur un serveur non boosté.
ATTACH_MAX_MB = max(1, _int("ATTACH_MAX_MB", 10))
# Autonomie : nombre de décisions identiques (même expéditeur) avant de te proposer qu'il trie seul.
AUTONOMY_THRESHOLD = max(3, _int("AUTONOMY_THRESHOLD", 10))
# OBSOLÈTE : plus aucun mail n'est écarté sans toi (les pubs vont dans une carte « lot » à valider).
# FILTERED_FOLDER reste lu pour les mails rangés dans « Écartés » par les anciennes versions.
FILTERED_ACTION = os.getenv("FILTERED_ACTION", "aucun").strip().lower()
FILTERED_FOLDER = os.getenv("FILTERED_FOLDER", "Écartés").strip() or "Écartés"
# Invitations acceptées automatiquement : adresses ou @domaines (séparés par des virgules), en plus des contacts
# de GREETINGS (ta famille). L'organisateur reçoit ta réponse « acceptée ».
AUTO_ACCEPT_INVITES_FROM = _list("AUTO_ACCEPT_INVITES_FROM") if os.getenv("AUTO_ACCEPT_INVITES_FROM") is not None \
    else []
# Désinscription proposée après N mails jetés ou écartés du même expéditeur.
UNSUB_THRESHOLD = max(2, _int("UNSUB_THRESHOLD", 5))
# Grand ménage du dimanche : mails restés plus de N jours dans la boîte de réception.
SWEEP_DAYS = max(3, _int("SWEEP_DAYS", 14))
# Envois confirmés depuis Discord : plafond par heure (garde-fou).
MAX_SENDS_PER_HOUR = max(1, _int("MAX_SENDS_PER_HOUR", 10))
# « J'espère que tu vas bien ? » seulement si ton dernier mail à la personne date de plus de N jours.
GREETING_AFTER_DAYS = max(1, _int("GREETING_AFTER_DAYS", 21))

# --- Claude ---
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
MODEL_TRIAGE = os.getenv("MODEL_TRIAGE", "claude-haiku-5-5")
MODEL_DRAFT = os.getenv("MODEL_DRAFT", "claude-sonnet-5-5")
DAILY_BUDGET_USD = _float("DAILY_BUDGET_USD", 2.0)
# Prix en dollars par million de jetons (entrée, sortie). Source : platform.claude.com, nov. 2026.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
}

# --- Discord ---
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DISCORD_CHANNEL_ID = _int("DISCORD_CHANNEL_ID", 0)
OWNER_USER_ID = _int("OWNER_USER_ID", 0)
REMINDER_HOURS = [int(h) for h in os.getenv("REMINDER_HOURS", "8,12,18").split(",") if h.strip().isdigit()]
TIMEZONE = os.getenv("TIMEZONE", "Europe/Paris")

DATA_DIR = ROOT / "data"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
]


def missing_for_live() -> list[str]:
    """Réglages obligatoires hors dry-run."""
    need = {
        "MY_EMAIL": MY_EMAIL,
        "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY,
        "DISCORD_BOT_TOKEN": DISCORD_BOT_TOKEN,
        "DISCORD_CHANNEL_ID": DISCORD_CHANNEL_ID,
        "OWNER_USER_ID": OWNER_USER_ID,
    }
    return [k for k, v in need.items() if not v]
