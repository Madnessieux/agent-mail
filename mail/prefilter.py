"""Pré-filtre en code (avant tout modèle) et nettoyage du corps des mails."""

import html as html_lib
import re
from email.utils import parseaddr
from html.parser import HTMLParser

from . import config
from .gmail_client import body_parts, header

IGNORED_CATEGORIES = {
    "CATEGORY_PROMOTIONS": "catégorie Promotions",
    "CATEGORY_SOCIAL": "catégorie Réseaux sociaux",
    "CATEGORY_UPDATES": "catégorie Mises à jour",
}

NO_REPLY = re.compile(r"(^|[._+-])(no-?reply|do-?not-?reply|donotreply|ne-?pas-?repondre|mailer-daemon|postmaster)([._+-]|@)", re.I)


def sender_address(msg: dict) -> str:
    return parseaddr(header(msg, "From"))[1].lower()


def always_keep(msg: dict, senders: list[str] | None = None, words: list[str] | None = None) -> str | None:
    """Raison de toujours retenir ce mail (liste ALWAYS_KEEP du .env), sinon None."""
    senders = config.ALWAYS_KEEP_SENDERS if senders is None else senders
    words = config.ALWAYS_KEEP_SUBJECT_WORDS if words is None else words
    sender = sender_address(msg)
    domain = sender.split("@")[-1]
    for s in senders:
        if sender == s or domain == s or domain.endswith("." + s):
            return f"toujours retenu ({s})"
    subject = header(msg, "Subject").lower()
    for w in words:
        if w in subject:
            return f"toujours retenu (objet : {w})"
    return None


def is_ignorable(msg: dict, my_email: str = config.MY_EMAIL) -> tuple[bool, str]:
    """(True, raison) si le mail ne mérite pas d'appel au modèle."""
    labels = set(msg.get("labelIds", []))
    sender = sender_address(msg)

    if my_email and sender == my_email:
        return True, "envoyé par moi"
    if "SENT" in labels or "DRAFT" in labels:
        return True, "envoyé par moi"
    if "SPAM" in labels or "TRASH" in labels:
        return True, "spam ou corbeille"
    keep = always_keep(msg)
    if keep:
        return False, keep
    for label, reason in IGNORED_CATEGORIES.items():
        if label in labels:
            return True, reason
    if header(msg, "List-Unsubscribe"):
        return True, "en-tête List-Unsubscribe"
    if header(msg, "Precedence").strip().lower() in {"bulk", "list", "junk"}:
        return True, f"Precedence {header(msg, 'Precedence').strip().lower()}"
    auto = header(msg, "Auto-Submitted").strip().lower()
    if auto and auto != "no":
        return True, "réponse automatique"
    if NO_REPLY.search(sender):
        return True, "expéditeur no-reply"
    return False, "retenu"


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        if tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "blockquote"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(raw_html: str) -> str:
    p = _HTMLText()
    p.feed(raw_html)
    return html_lib.unescape("".join(p.out))


# Début d'une citation d'un message précédent (FR et EN, Gmail, Outlook, Apple Mail).
_QUOTE_START = re.compile(
    r"^\s*("
    r"Le .{5,120}a écrit\s*:"
    r"|On .{5,120}wrote\s*:"
    r"|-{2,}\s*(Message d'origine|Original Message|Forwarded message|Message transféré)\s*-{2,}"
    r"|De\s*:\s.+"
    r"|From\s*:\s.+"
    r")\s*$",
    re.I,
)
# Début d'une signature.
_SIGNATURE_START = re.compile(
    r"^\s*(--\s*|__+|Envoyé de mon (iPhone|iPad|téléphone)|Sent from my \w+|Cordialement,?|Bien à (vous|toi),?|Best regards,?)\s*$",
    re.I,
)


def _full_text(msg: dict) -> str:
    plain, raw_html = body_parts(msg)
    text = plain if plain.strip() else html_to_text(raw_html)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def quoted_context(msg: dict, max_chars: int = 2500) -> str:
    """Messages précédents cités ou transférés sous le mail (utile pour comprendre de quoi il parle)."""
    lines = _full_text(msg).split("\n")
    for i, line in enumerate(lines):
        if _QUOTE_START.match(line):
            rest = [re.sub(r"^\s*(>\s*)+", "", x) for x in lines[i:]]
            out = re.sub(r"\n{3,}", "\n\n", "\n".join(rest)).strip()
            out = re.sub(r"[ \t]{2,}", " ", out)
            return out[:max_chars] + (" […]" if len(out) > max_chars else "")
    return ""


def clean_body(msg: dict, max_chars: int = config.BODY_MAX_CHARS) -> str:
    """Texte utile du mail : sans citations ni signature, tronqué."""
    text = _full_text(msg)

    kept: list[str] = []
    for line in text.split("\n"):
        if _QUOTE_START.match(line):
            break  # tout ce qui suit est l'historique de la conversation
        if line.lstrip().startswith(">"):
            continue  # ligne citée
        if _SIGNATURE_START.match(line) and len(kept) > 0:
            kept.append(line)  # on garde la formule de politesse, pas ce qui suit
            break
        kept.append(line)

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rsplit(" ", 1)[0] + " […]"
    return cleaned
