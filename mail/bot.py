"""Bot Discord « Agent Mail » : poste un message par mail retenu et exécute tes réactions en direct.

Il n'obéit qu'à OWNER_USER_ID et n'écrit que dans DISCORD_CHANNEL_ID (et les fils de ce salon).
"""

import asyncio
import io
import json
import logging
import re
import time
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

from . import config, learn, llm, pipeline
from .gmail_client import (DraftChanged, Gmail, GmailActions, HistoryExpired, create_calendar_event, draft_link,
                           header, mail_link, unanswered_sent)
from .gmail_client import (agenda_today, archive, calendar_invite, get_attachment, human_size, inbox_older,
                           markup_to_plain, respond_invite, unsubscribe_one_click)
from . import ics
from .prefilter import _full_text, clean_body
from .state import State

log = logging.getLogger("agent-mail")

# Un fil permanent par service : le salon ne contient que les mails.
# Anciens fils de service (archivés au démarrage) ; les noms servent aussi d'étiquette aux propositions du bilan.
SERVICES = {
    "reminders": "⏳ Rappels & relances",
    "agenda": "📅 Agenda",
    "learning": "🎓 Apprentissage",
    "costs": "💰 Coûts",
    "filtered": "🗂️ Mails écartés",
}

def needs_you(post: dict) -> bool:
    """Le mail mérite une notification : action à faire, réponse prête, invitation, rendez-vous, sensible ou suspect.
    Les autres cartes arrivent sans mention (aucune notification si le salon est réglé sur « @mentions uniquement »)."""
    return bool(post.get("state") in ("action", "suspect") or post.get("draft_id") or post.get("invite")
                or post.get("event") or post.get("sensitive") or post.get("relance"))


OFFER_LABELS = {**SERVICES, "learning": "🎓 Proposition", "agenda": "📅 Invitation à envoyer", "sweep": "🧹 Grand ménage",
                "reminders": "🧹 Grand ménage"}

SEND_WORDS = {"envoie", "envoies", "envoyer", "envoie le", "envoie-le", "envoie le mail", "ok envoie", "go", "c'est bon envoie"}
# Indices d'un rendez-vous dans un mail envoyé (évite d'appeler le modèle pour chaque envoi).
RDV_HINT = re.compile(
    r"\b(rdv|rendez-vous|r[ée]union|entretien|appel|call|visio|meet|teams|zoom|caf[ée]|d[ée]jeuner|d[îi]ner|"
    r"lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|demain)\b|\b\d{1,2}\s?[h:]\s?\d{0,2}\b|\b\d{1,2}/\d{1,2}\b",
    re.I)

STATE_EMOJI = {"action": "🔴", "info": "🔵", "inutile": "⚪", "suspect": "🚩"}
LEGEND = "👍 conseil · ✅ lu, garder · 🗑️ corbeille · ✏️ répondre · 📨 ranger"


def norm_emoji(e: str) -> str:
    return e.replace("️", "")


JOURS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]


def fmt_event(ev: dict) -> str:
    if ev.get("all_day"):
        d = datetime.strptime(ev["start"], "%Y-%m-%d")
        return f"{JOURS[d.weekday()]} {d:%d/%m}"
    d = datetime.strptime(ev["start"], "%Y-%m-%dT%H:%M")
    return f"{JOURS[d.weekday()]} {d:%d/%m} {d:%H:%M}" + (f" ({ev['location']})" if ev.get("location") else "")


def proposal_text(p: dict) -> str | None:
    """Action proposée par l'agent, en clair (None s'il n'en propose pas)."""
    advice = p.get("advice") or "Pas de conseil"
    if advice == "Corbeille":
        return "supprimer"
    if advice == "Garder":
        return "garder dans la boîte de réception"
    if advice == "Répondre":
        if p.get("status") == "replied":
            return None
        return "répondre" + (" (brouillon prêt)" if p.get("draft_msg_id") else "")
    if advice.startswith("Ranger dans "):
        return "ranger dans " + advice.removeprefix("Ranger dans ")
    return None


def render(n: int, p: dict) -> str:
    """Texte de la carte d'un mail dans le salon (réduite à une ligne une fois le mail traité)."""
    if p.get("status") == "done":
        subj = re.sub(r"^((re|tr|fw|fwd)\s*:\s*)+", "", p.get("subject") or "", flags=re.I).strip()[:80]
        return f"✅ **#{n} · {p['sender_name']}** · {subj} → {p.get('note') or 'traité'}"
    head, body = card_parts(n, p, 1850, DRAFT_PREVIEW)
    return "\n\n".join(x for x in (head, body) if x)[:1960]


CARD_COLORS = {"suspect": 0x992D22, "action": 0xE74C3C, "reply": 0xE67E22, "invite": 0x9B59B6, "info": 0x3498DB,
               "inutile": 0x95A5A6, "replied": 0x2ECC71, "lot": 0x95A5A6, "sweep": 0x1ABC9C,
               "briefing": 0xF1C40F, "report": 0x34495E}


def card_color(p: dict) -> int:
    """Couleur du cadre : rouge = action, orange = réponse prête, violet = agenda, bleu = info, gris = sans intérêt."""
    if p.get("state") == "suspect":
        return CARD_COLORS["suspect"]
    if p.get("status") == "replied":
        return CARD_COLORS["replied"]
    if p.get("draft_id") or p.get("writing") or p.get("relance"):
        return CARD_COLORS["reply"]
    if p.get("invite") or p.get("event"):
        return CARD_COLORS["invite"]
    if p.get("state") == "action" or p.get("sensitive"):
        return CARD_COLORS["action"]
    return CARD_COLORS.get(p.get("state") or "info", CARD_COLORS["info"])


def card_link(p: dict) -> str | None:
    """Lien du titre de la carte : ta page Outlook si elle est réglée, sinon le mail dans Gmail."""
    if config.OUTLOOK_LINK:
        return config.OUTLOOK_LINK if config.OUTLOOK_LINK.startswith("http") else None
    return mail_link(p["gmail_id"]) if p.get("gmail_id") else None


def card_embed(n: int, p: dict) -> discord.Embed | None:
    """Carte Discord encadrée et colorée d'un mail en attente (None une fois traité : une simple ligne suffit)."""
    if p.get("status") == "done":
        return None
    _, body = card_parts(n, p, 3900, 1500)
    title = p.get("subject") or "(sans objet)"
    if p.get("tu") is not None:
        title += " [TU]" if p["tu"] else " [VOUS]"
    if p.get("sensitive"):
        title += " ⚠️"
    e = discord.Embed(title=title[:256], url=card_link(p), description=body[:4000] or None, color=card_color(p))
    who = p.get("sender_name") or p.get("sender") or ""
    e.set_author(name=(f"↩️ #{n} · Relance à {who}" if p.get("relance") else
                       f"{STATE_EMOJI.get(p.get('state'), '🔵')} #{n} · {who}")[:256])
    return e


def card_content(n: int, p: dict, ping: bool) -> str | None:
    """Texte au-dessus du cadre : la ligne d'un mail traité, ou ta mention (avec de quoi lire la notification)."""
    if p.get("status") == "done":
        return render(n, p)
    if not ping:
        return None
    who = f"↩️ Relance à **{p.get('sender_name')}**" if p.get("relance") else f"{STATE_EMOJI.get(p.get('state'), '🔵')} **{p.get('sender_name')}**"
    return f"<@{config.OWNER_USER_ID}> {who} · {(p.get('subject') or '')[:90]}"


def text_embed(text: str, color: int, titled: bool = True) -> discord.Embed:
    """Cadre coloré à partir d'un texte : 1re ligne en titre (sans le gras), le reste dans le corps."""
    first, _, rest = text.partition("\n")
    if not titled:
        return discord.Embed(description=rest.strip()[:4000] or None, color=color)
    return discord.Embed(title=first.replace("**", "").strip()[:256], description=rest.strip()[:4000] or None, color=color)


def card_parts(n: int, p: dict, budget: int, preview: int) -> tuple[str, str]:
    """En-tête et corps de la carte ; l'aperçu du brouillon prend la place qui reste dans budget."""
    head = (f"↩️ **#{n} · Relance à {p['sender_name']}**" if p.get("relance") else
            f"{STATE_EMOJI.get(p['state'], '🔵')} **#{n} · {p['sender_name']}**")
    head += f" · {p['subject'][:180]}"
    if p.get("tu") is not None:
        head += " [TU]" if p["tu"] else " [VOUS]"
    if p.get("sensitive"):
        head += " ⚠️"
    prop = proposal_text(p)
    if prop is None:
        tip = "👉 Pas de proposition : à toi de choisir"
    else:
        tip = f"👉 **Je propose : {prop}**"
        if p.get("advice_reason"):
            tip += f" ({p['advice_reason']})"
        if p.get("reply_hint") and p.get("status") != "replied":
            tip += f", {p['reply_hint'][0].lower()}{p['reply_hint'][1:]}"
    if config.OUTLOOK_LINK:
        links = "✏️ Brouillon prêt dans tes Brouillons Outlook" if p.get("draft_msg_id") else ""
    else:
        links = f"[Mail](<{mail_link(p['gmail_id'])}>)"
        if p.get("draft_msg_id"):
            links += f" · ✏️ [Brouillon](<{draft_link(p['draft_msg_id'])}>)"
    atts = p.get("attachments") or []
    if atts:
        def short(x: str) -> str:
            return x if len(x) <= 45 else x[:40] + "…" + x[-4:]
        names = ", ".join(f"{short(a['name'])} ({human_size(a['size'])})" for a in atts[:3])
        links = (links + "\n" if links else "") + f"📎 {names}" + (f" + {len(atts) - 3} autre(s)" if len(atts) > 3 else "")
    inv = p.get("invite")
    if inv:
        state = {"accept": " · ✅ acceptée", "maybe": " · 🤔 peut-être", "decline": " · ❌ refusée"}.get(p.get("rsvp") or "", "")
        if state and p.get("rsvp_auto"):
            state += " automatiquement (famille)"
        line = ("❌ **Événement annulé** : " if inv.get("cancelled") else "📨 **Invitation** : ") + \
            f"{inv['title']} · {ics.fmt(inv)} · de {inv['organizer']}{state}"
        links = (links + "\n" if links else "") + line
    ev = p.get("event")
    if ev:
        when = fmt_event(ev)
        links = (links + "\n" if links else "") + f"📅 {ev['title']} · {when}" + \
            (" · ✅ dans l'agenda" if p.get("cal_added") else "")
    if p.get("status") == "replied":
        links = (links + "\n" if links else "") + "📤 **Répondu** : choisis où va le mail, ou laisse-le."
    rest = "\n\n".join(x for x in (head, p.get("summary") or "", tip, links) if x)
    # Un message Discord fait 2000 caractères au plus (4096 dans un cadre) : l'aperçu prend la place qui reste.
    room = min(preview, budget - len(rest) - 260)
    parts = [p.get("summary") or "", tip, draft_block(p, room) if room >= 120 else "", links]
    return head, "\n\n".join(x for x in parts if x)


DRAFT_PREVIEW = 900  # caractères du brouillon affichés sur la carte au plus


def draft_block(p: dict, limit: int = DRAFT_PREVIEW) -> str:
    """Brouillon de réponse affiché sur la carte, tant que le mail n'a pas reçu de réponse."""
    if p.get("status") in ("replied", "done"):
        return ""
    if p.get("writing"):
        return "✍️ *J'écris le brouillon…*"
    text = (p.get("draft_text") or "").strip()
    if not text or not p.get("draft_id"):
        return ""
    cut = len(text) > limit
    if cut:
        text = text[:limit].rsplit(" ", 1)[0] + " […]"
    # quoted() ajoute « > » au début de chaque ligne : on compte large pour ne jamais dépasser.
    out = "✏️ **Brouillon** (rien ne part sans ton 📤 Envoyer puis ta confirmation) :\n" + quoted(text, limit=limit + 10)
    if cut:
        out += "\n*Texte complet : ✏️ Modifier.*"
    return out + recipients_line(p.get("others") or [], bool(p.get("reply_all")))


class ActionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"am:(?!menu:)(?P<action>[a-z]+):(?P<n>\d+)(?::(?P<i>\d+))?"):
    """Bouton sous un message. L'identifiant porte l'action et le numéro du mail : il marche encore après un redémarrage."""

    def __init__(self, action: str, n: int, i: int | None = None, label: str | None = None,
                 emoji: str | None = None, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                 row: int | None = None):
        cid = f"am:{action}:{n}" + (f":{i}" if i is not None else "")
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=cid, row=row))
        self.action, self.n, self.i = action, n, i

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["n"]), int(match["i"]) if match["i"] else None)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_button(interaction, self.action, self.n, self.i)


def advice_label(p: dict) -> str | None:
    a = p.get("advice") or "Pas de conseil"
    if a == "Pas de conseil":
        return None
    if a.startswith("Ranger dans "):
        a = "Ranger : " + a.removeprefix("Ranger dans ").split("/")[-1]
    return a[:40]


class MenuSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"am:menu:(?P<n>\d+)"):
    """Menu déroulant « Plus d'actions » : regroupe les actions secondaires pour alléger le fil."""

    def __init__(self, n: int, options: list[discord.SelectOption] | None = None, row: int = 1):
        options = options or [discord.SelectOption(label="…", value="full")]
        super().__init__(discord.ui.Select(custom_id=f"am:menu:{n}", placeholder="➕ Plus d'actions…",
                                           options=options, min_values=1, max_values=1, row=row))
        self.n = n

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["n"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        value = (interaction.data or {}).get("values", [None])[0]
        if value and interaction.client.claim(interaction):
            await interaction.client.on_button(interaction, value, self.n, None, claimed=True)
            await interaction.client.refresh(self.n)  # remet le menu à zéro


def actions_view(n: int, p: dict, where: str = "thread", thread_url: str | None = None) -> discord.ui.View:
    """Fil : 4 actions principales + Outlook, puis un menu pour le reste. Salon : tri rapide + lien vers le fil."""
    v = discord.ui.View(timeout=None)
    advice = p.get("advice") or "Pas de conseil"
    star = discord.ButtonStyle.primary
    # Le conseil met en avant le bouton concerné ; un bouton « 👍 » à part seulement pour « Ranger dans X ».
    if advice.startswith("Ranger dans "):
        v.add_item(ActionButton("advice", n, label=advice_label(p), emoji="👍", style=star))
    if p.get("status") != "replied":
        rep = advice == "Répondre"
        v.add_item(ActionButton("draft", n, label="Répondre" + (" (conseillé)" if rep else ""), emoji="✏️",
                                style=star if rep else discord.ButtonStyle.secondary))
    keep = advice == "Garder"
    v.add_item(ActionButton("keep", n, label="Garder" + (" (conseillé)" if keep else ""), emoji="✅",
                            style=star if keep else discord.ButtonStyle.success))
    tr = advice == "Corbeille"
    v.add_item(ActionButton("trash", n, label="Corbeille" + (" (conseillé)" if tr else ""), emoji="🗑️",
                            style=star if tr else discord.ButtonStyle.danger))
    if where == "channel":
        if thread_url:
            v.add_item(discord.ui.Button(label="Ouvrir le fil", emoji="💬", url=thread_url))
        return v
    v.add_item(ActionButton("folder", n, label="Ranger", emoji="📂"))
    v.add_item(MenuSelect(n, menu_options(p)))
    return v


def menu_options(p: dict) -> list[discord.SelectOption]:
    """Actions secondaires du menu « Plus d'actions »."""
    opts = []
    opts.append(discord.SelectOption(label="Voir le mail complet", value="full", emoji="📄"))
    if p.get("attachments"):
        opts.append(discord.SelectOption(label=f"Pièces jointes ({len(p['attachments'])})", value="att", emoji="📎"))
    if p.get("event") and not p.get("cal_added"):
        opts.append(discord.SelectOption(label="Ajouter le rendez-vous à l'agenda", value="cal", emoji="📅"))
    if config.OUTLOOK_LINK:
        opts.append(discord.SelectOption(label="Ouvrir Outlook", value="outlook", emoji="📬"))
    opts.append(discord.SelectOption(label="Bloquer l'expéditeur", value="blk", emoji="🚫",
                                     description="Ses prochains mails iront à la corbeille"))
    return opts


COMMON_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "outlook.fr", "hotmail.com", "hotmail.fr", "live.com",
                  "live.fr", "yahoo.com", "yahoo.fr", "icloud.com", "me.com", "orange.fr", "wanadoo.fr", "free.fr",
                  "sfr.fr", "laposte.net", "gmx.fr", "gmx.com", "proton.me", "protonmail.com", "msn.com"}


def block_view(n: int, sender: str) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    domain = sender.split("@")[-1].lower()
    v.add_item(ActionButton("blkc", n, 0, label=f"Cette adresse ({sender[:60]})", emoji="🚫", style=discord.ButtonStyle.danger))
    own = config.MY_EMAIL.split("@")[-1] if config.MY_EMAIL else ""
    if domain not in COMMON_DOMAINS and domain != own:
        v.add_item(ActionButton("blkc", n, 1, label=f"Tout @{domain[:60]}", emoji="🚫", style=discord.ButtonStyle.danger))
    return v


class EditModal(discord.ui.Modal):
    """Fenêtre d'édition directe du brouillon : ton texte remplace le brouillon tel quel (aucun modèle)."""

    def __init__(self, bot: "AgentMailBot", n: int, text: str):
        super().__init__(title=f"Modifier le brouillon #{n}"[:45], timeout=None)
        self.bot, self.n = bot, n
        self.body = discord.ui.TextInput(label="Texte du mail (sans la signature)", style=discord.TextStyle.paragraph,
                                         default=text[:4000], max_length=4000, required=True)
        self.add_item(self.body)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.bot.save_edited_draft(self.n, str(self.body.value))


class InstructionModal(discord.ui.Modal):
    """Fenêtre « Consigne » : ta consigne réécrit le brouillon (ex. « plus court », « propose vendredi »)."""

    def __init__(self, bot: "AgentMailBot", n: int):
        super().__init__(title=f"Consigne pour le brouillon #{n}"[:45], timeout=None)
        self.bot, self.n = bot, n
        self.text = discord.ui.TextInput(label="Ce que je dois changer", style=discord.TextStyle.paragraph,
                                         placeholder="Ex. : plus court, propose plutôt vendredi, ton plus chaleureux",
                                         max_length=500, required=True)
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        post = self.bot.state.post_by_number(self.n)
        if post and post["status"] not in ("done", "replied"):
            await self.bot.dispatch_draft(post, str(self.text.value).strip())


def outlook_view() -> discord.ui.View | None:
    if not config.OUTLOOK_LINK:
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label="Ouvrir Outlook", emoji="📬", url=config.OUTLOOK_LINK))
    return v


def draft_view(n: int, others: list[str], reply_all: bool) -> discord.ui.View | None:
    """Sous un brouillon : choix « répondre à l'expéditeur / à tous » (s'il y a d'autres destinataires) + Outlook."""
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("send", n, label="Envoyer", emoji="📤", style=discord.ButtonStyle.success))
    v.add_item(ActionButton("edit", n, label="Modifier", emoji="✏️"))
    if others:
        if reply_all:
            v.add_item(ActionButton("one", n, label="Répondre à l'expéditeur seul", emoji="👤"))
        else:
            v.add_item(ActionButton("all", n, label=f"Répondre à tous ({len(others) + 1})", emoji="👥"))
    return v


def invite_view(k: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("inv", k, label="Envoyer l'invitation", emoji="📨", style=discord.ButtonStyle.success))
    v.add_item(ActionButton("invno", k, label="Ignorer", emoji="✖️"))
    return v


def rsvp_view(n: int, current: str | None = None) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    for key, label, emoji, style in (("accept", "Accepter", "✅", discord.ButtonStyle.success),
                                     ("maybe", "Peut-être", "🤔", discord.ButtonStyle.secondary),
                                     ("decline", "Refuser", "❌", discord.ButtonStyle.danger)):
        idx = ["accept", "maybe", "decline"].index(key)
        v.add_item(ActionButton("rsvp", n, idx, label=label + (" (choisi)" if current == key else ""), emoji=emoji,
                                style=discord.ButtonStyle.primary if current == key else style))
    return v


def confirm_view(n: int, digest: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("confirm", n, digest, label="Confirmer l'envoi", emoji="✅", style=discord.ButtonStyle.success))
    v.add_item(ActionButton("cancel", n, label="Annuler", emoji="✖️"))
    return v


ORG_HINTS = re.compile(r"(no-?reply|newsletter|info|contact|support|team|équipe|service|notification|news|bonjour|hello)",
                       re.I)


def thread_title(sender_name: str, sender: str, label: str = "", short: str = "", subject: str = "") -> str:
    """Nom du fil : « MD - CV Paul » (initiales d'une personne, ou nom court d'une organisation)."""
    if not label:
        words = [w for w in re.split(r"\s+", sender_name or "") if w]
        person = (len(words) >= 2 and all(re.fullmatch(r"[A-Za-zÀ-ÿ'-]+", w) for w in words)
                  and not ORG_HINTS.search(sender_name + " " + sender))
        if person:
            first = "".join(x[0] for x in words[0].split("-") if x)
            label = (first + words[-1][0]).upper()
        else:
            label = (sender_name or sender.split("@")[-1].split(".")[0]).strip()[:24]
    title = short or re.sub(r"^((re|tr|fw|fwd)\s*:\s*)+", "", subject or "", flags=re.I).strip()[:50] or "Mail"
    return f"{label} - {title}"[:95]


def strip_signature(text: str) -> str:
    sig = markup_to_plain(config.SIGNATURE).strip() if config.SIGNATURE else ""
    t = text.rstrip()
    if sig and t.endswith(sig):
        t = t[: -len(sig)].rstrip()
    return t


def quoted(text: str, limit: int = 3500) -> str:
    text = text.strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + " […]"
    return "\n".join("> " + line if line.strip() else "> " for line in text.split("\n"))


def chunks(text: str, size: int = 1900) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            if cur:
                out.append(cur); cur = ""
            out.append(line[:size]); line = line[size:]
        if len(cur) + len(line) + 1 > size:
            out.append(cur); cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out or [""]


def recipients_line(others: list[str], reply_all: bool) -> str:
    if not others:
        return ""
    if reply_all:
        return f"\n👥 Réponse à tous : l'expéditeur + Cc {', '.join(others[:6])}{' …' if len(others) > 6 else ''}"
    return f"\n👤 Réponse à l'expéditeur seul ({len(others)} autre(s) destinataire(s) possible(s))"


class FolderSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"af:(?P<step>cat|sub):(?P<n>\d+)"):
    """Menu « Autre dossier » : d'abord la catégorie, puis le sous-dossier (Discord limite un menu à 25 choix)."""

    def __init__(self, n: int, step: str = "cat", options: list[discord.SelectOption] | None = None,
                 placeholder: str | None = None, row: int | None = None):
        options = (options or [discord.SelectOption(label="…", value="…")])[:25]
        super().__init__(discord.ui.Select(custom_id=f"af:{step}:{n}", options=options, min_values=1, max_values=1,
                                           placeholder=placeholder or "📂 Autre dossier…", row=row))
        self.n, self.step = n, step

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["n"]), match["step"])

    async def callback(self, interaction: discord.Interaction) -> None:
        value = (interaction.data or {}).get("values", [None])[0]
        if value and interaction.client.claim(interaction):
            await interaction.client.on_folder_pick(interaction, self.n, self.step, value)


def folder_tree(folders: list[str]) -> dict[str, list[str]]:
    """{catégorie: [dossiers de cette catégorie, la catégorie elle-même en premier si elle existe]}."""
    tree: dict[str, list[str]] = {}
    for f in sorted(folders, key=lambda x: (x.split("/")[0].lower(), x.count("/"), x.lower())):
        tree.setdefault(f.split("/")[0], []).append(f)
    return tree


def category_options(all_folders: list[str]) -> list[discord.SelectOption]:
    tree = folder_tree(all_folders or [])
    return [discord.SelectOption(label=cat[:100], value=cat[:100],
                                 description=(f"{len(items) - (1 if items[0] == cat else 0)} sous-dossier(s)"
                                              if len(items) > 1 or items[0] != cat else None))
            for cat, items in tree.items()]


def folders_view(n: int, folders: list[str], all_folders: list[str] | None = None,
                 new_folder: str | None = None) -> discord.ui.View:
    """Dossiers proposés en boutons, création d'un dossier proposé, puis menu pour tous les autres."""
    v = discord.ui.View(timeout=None)
    for i, f in enumerate(folders[:3]):
        v.add_item(ActionButton("f", n, i, label=f[:80], row=0))
    if new_folder:
        v.add_item(ActionButton("nf", n, label=f"Créer « {new_folder} »"[:80], emoji="➕", row=0))
    opts = category_options(all_folders or [])
    if opts:
        v.add_item(FolderSelect(n, "cat", opts))
    return v


LOT_MAX = 15        # mails par carte de lot (taille d'un message Discord)
LOT_WINDOW = 3600   # un nouveau lot au plus toutes les heures


def lot_open_items(lot: dict) -> list[tuple[int, dict]]:
    return [(i, it) for i, it in enumerate(lot["items"]) if it.get("status", "open") == "open"]


def lot_render(k: int, lot: dict) -> str:
    """Texte de la carte d'un lot de mails sans intérêt (réduite à une ligne une fois traitée)."""
    items = lot["items"]
    out_n = sum(1 for it in items if it.get("status") == "out")
    if lot.get("done"):
        trash = sum(1 for it in items if it.get("status") == "trash")
        keep = sum(1 for it in items if it.get("status") == "keep")
        parts = []
        if trash:
            parts.append(f"{trash} supprimé(s), récupérables 30 jours dans la corbeille")
        if keep:
            parts.append(f"{keep} gardé(s) dans la boîte de réception")
        if out_n:
            parts.append(f"{out_n} sorti(s) du lot")
        return f"✅ **Lot #{k}** → " + (" · ".join(parts) or "plus rien à traiter")
    opened = lot_open_items(lot)
    lines = [f"🗑️ **Lot #{k} · {len(opened)} mail(s) sans intérêt** (pubs, newsletters, réseaux sociaux…)",
             "👉 **Je propose : tout supprimer** (récupérable 30 jours dans la corbeille)", ""]
    for j, (_, it) in enumerate(opened, 1):
        lines.append(f"{j}. **{(it.get('sender_name') or it['sender'])[:30]}** · {it['subject'][:60]}")
    lines.append("")
    lines.append("Un mail à garder ? Sors-le du lot avec le menu : il aura sa propre carte."
                 + (f" ({out_n} déjà sorti(s))" if out_n else ""))
    return "\n".join(lines)


class LotSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"al:out:(?P<k>\d+)"):
    """Menu d'un lot : les mails choisis sortent du lot et reçoivent chacun leur carte complète."""

    def __init__(self, k: int, options: list[discord.SelectOption] | None = None):
        options = (options or [discord.SelectOption(label="…", value="0")])[:25]
        super().__init__(discord.ui.Select(custom_id=f"al:out:{k}", options=options, min_values=1,
                                           max_values=len(options), placeholder="📤 Sortir un mail du lot…", row=1))
        self.k = k

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["k"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if values and interaction.client.claim(interaction):
            await interaction.client.on_lot_out(interaction, self.k, [int(v) for v in values if v.isdigit()])


def lot_view(k: int, lot: dict) -> discord.ui.View | None:
    opened = lot_open_items(lot)
    if lot.get("done") or not opened:
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("lotdel", k, label=f"Tout supprimer ({len(opened)})", emoji="✅",
                            style=discord.ButtonStyle.primary, row=0))
    v.add_item(ActionButton("lotkeep", k, label="Tout garder", emoji="📥", row=0))
    opts = [discord.SelectOption(label=f"{j}. {(it.get('sender_name') or it['sender'])[:30]} · {it['subject']}"[:100],
                                 value=str(i))
            for j, (i, it) in enumerate(opened, 1)]
    v.add_item(LotSelect(k, opts))
    return v


SWEEP_MAX = 15  # mails par carte de grand ménage (le reste revient ensuite)
SWEEP_MARK = {"trash": "🗑️", "archive": "📦", "kept": "📌", "gone": "↪️"}


def types_ns(**kw):
    """Petit objet avec un attribut id (pour mark_answered sans message Discord sous la main)."""
    return types.SimpleNamespace(**kw)


def sweep_render(k: int, data: dict) -> str:
    items = data["items"]
    opened = [x for x in items if x["st"] == "open"]
    if not opened:
        counts = {s: len([x for x in items if x["st"] == s]) for s in SWEEP_MARK}
        parts = [f"{counts['trash']} supprimé(s)" if counts["trash"] else "",
                 f"{counts['archive']} archivé(s)" if counts["archive"] else "",
                 f"{counts['kept']} gardé(s)" if counts["kept"] else "",
                 f"{counts['gone']} déjà rangé(s) ailleurs" if counts["gone"] else ""]
        return f"✅ **Grand ménage #{k}** → " + (", ".join(p for p in parts if p) or "rien à faire")
    lines = [f"🧹 **Grand ménage #{k}** : {len(opened)} mail(s) dans ta boîte depuis plus de "
             f"{config.SWEEP_DAYS} jours. Tu les jettes ?"]
    for i, x in enumerate(items, 1):
        line = f"{i}. {x['from'][:30]} · {x['subject'][:60]}"
        lines.append(f"• {line}" if x["st"] == "open" else f"{SWEEP_MARK.get(x['st'], '•')} ~~{line}~~")
    if data.get("more"):
        lines.append(f"(+{data['more']} autre(s) : écris « ménage » quand celui-ci est fini)")
    lines.append(f"🗑️ corbeille = récupérable 30 jours · 📦 archive = sort de la boîte, reste dans « Tous les "
                 f"messages » · 📌 garder encore = je n'en reparle pas avant {config.SWEEP_DAYS} jours.")
    return "\n".join(lines)[:1990]


class SweepSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"as:keep:(?P<k>\d+)"):
    """Menu du grand ménage : les mails choisis restent dans ta boîte, sans relance avant SWEEP_DAYS jours."""

    def __init__(self, k: int, options: list[discord.SelectOption] | None = None):
        options = (options or [discord.SelectOption(label="…", value="0")])[:25]
        super().__init__(discord.ui.Select(custom_id=f"as:keep:{k}", options=options, min_values=1,
                                           max_values=len(options), placeholder="📌 Garder encore…", row=1))
        self.k = k

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["k"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if values and interaction.client.claim(interaction):
            await interaction.client.on_sweep_keep(interaction, self.k, [int(v) for v in values if v.isdigit()])


def sweep_view(k: int, data: dict) -> discord.ui.View | None:
    opened = [(i, x) for i, x in enumerate(data["items"]) if x["st"] == "open"]
    if not opened:
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("sweepdel", k, label=f"Tout supprimer ({len(opened)})", emoji="🗑️",
                            style=discord.ButtonStyle.danger, row=0))
    v.add_item(ActionButton("sweep", k, label="Tout archiver", emoji="📦", row=0))
    opts = [discord.SelectOption(label=f"{i + 1}. {x['from'][:30]} · {x['subject']}"[:100], value=str(i)) for i, x in opened]
    v.add_item(SweepSelect(k, opts))
    return v


DASH_GROUPS = [  # (couleur de la carte, libellé) dans l'ordre d'importance
    ("suspect", "🚩 suspect(s) : ne clique sur aucun lien"),
    ("action", "🔴 à traiter (action ou mail sensible)"),
    ("reply", "🟠 réponse(s) prête(s) à envoyer"),
    ("invite", "🟣 invitation(s) ou rendez-vous"),
    ("replied", "🟢 répondu(s), à ranger"),
    ("info", "🔵 info(s) à ranger ou garder"),
    ("inutile", "⚪ sans intérêt"),
]
DASH_REFRESH = 20  # secondes entre deux vérifications du tableau de bord


def dashboard_embed(entries: list[tuple[str, dict]], lots: int, offers: int, plan: int, base_url: str,
                    now: datetime) -> discord.Embed:
    """Tableau de bord : combien de mails t'attendent, par urgence, et les plus importants en lien direct.
    entries : (groupe de couleur, carte) pour chaque mail en attente."""
    order = {g: i for i, (g, _) in enumerate(DASH_GROUPS)}
    color_to_group = {CARD_COLORS[g]: g for g, _ in DASH_GROUPS}
    counts: dict[str, int] = {}
    for g, _ in entries:
        counts[g] = counts.get(g, 0) + 1
    lines = []
    for g, label in DASH_GROUPS:
        if counts.get(g):
            lines.append(f"**{counts[g]}** {label}")
    if lots:
        lines.append(f"**{lots}** lot(s) de pubs à vider")
    if offers:
        lines.append(f"**{offers}** proposition(s) de l'agent sans réponse")
    if not lines:
        desc = "✅ **Tout est traité.** Rien ne t'attend."
        color = CARD_COLORS["replied"]
    else:
        top = sorted(entries, key=lambda e: (order.get(e[0], 99), e[1]["n"]))[:10]
        links = []
        for g, p in top:
            subj = re.sub(r"[\[\]]", "", (p.get("subject") or "(sans objet)"))[:50]
            links.append(f"{STATE_EMOJI_BY_GROUP.get(g, '•')} [#{p['n']} {p.get('sender_name') or p.get('sender')} · {subj}]"
                         f"(<{base_url}/{p['discord_id']}>)")
        more = len(entries) - len(top)
        desc = "\n".join(lines) + ("\n\n**À voir en premier**\n" + "\n".join(links) if links else "") + \
            (f"\n… et {more} autre(s) plus bas." if more > 0 else "")
        color = CARD_COLORS.get(top[0][0], CARD_COLORS["info"]) if top else CARD_COLORS["lot"]
    e = discord.Embed(title="📋 Tableau de bord · tes mails", description=desc[:4000], color=color)
    tips = f"✅ applique les {plan} proposition(s) d'un coup" if plan else "rien à valider d'un coup"
    e.set_footer(text=f"Mis à jour à {now:%H:%M} · {tips}")
    return e


STATE_EMOJI_BY_GROUP = {"suspect": "🚩", "action": "🔴", "reply": "🟠", "invite": "🟣", "replied": "🟢", "info": "🔵",
                        "inutile": "⚪"}


def dashboard_view(plan: int) -> discord.ui.View | None:
    if not plan:
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(ActionButton("okall", 0, label=f"Valider les {plan} propositions", emoji="✅",
                            style=discord.ButtonStyle.success))
    return v


def card_group(p: dict) -> str:
    """Groupe d'urgence d'une carte, d'après sa couleur."""
    c = card_color(p)
    for g, _ in DASH_GROUPS:
        if CARD_COLORS[g] == c:
            return g
    return "info"


def card_view(n: int, p: dict, all_folders: list[str] | None = None) -> discord.ui.View:
    """Boutons de la carte d'un mail. Ligne 1 : ✅ la proposition de l'agent, puis les autres choix.
    Ligne 2 : dossiers pertinents. Ligne 3 : réponse à une invitation. Puis « Autre dossier » et « Plus d'actions »."""
    advice = p.get("advice") or "Pas de conseil"
    replied = p.get("status") == "replied"
    if p.get("draft_id") and not replied and not p.get("writing"):
        return reply_card_view(n, p, all_folders)
    v = discord.ui.View(timeout=None)
    star, other = discord.ButtonStyle.primary, discord.ButtonStyle.secondary
    target = advice.removeprefix("Ranger dans ") if advice.startswith("Ranger dans ") else None
    if target:
        v.add_item(ActionButton("advice", n, label=f"Ranger : {target.split('/')[-1]}"[:80], emoji="✅",
                                style=star, row=0))
    choices = [("draft", "Répondre", "✏️", "Répondre"), ("keep", "Garder", "📥", "Garder"),
               ("trash", "Supprimer", "🗑️", "Corbeille")]
    if replied:
        choices = choices[1:]
    choices.sort(key=lambda c: c[3] != advice)  # la proposition en premier
    for action, label, emoji, adv in choices:
        if adv == advice:
            v.add_item(ActionButton(action, n, label=label, emoji="✅", style=star, row=0))
        else:
            v.add_item(ActionButton(action, n, label=label, emoji=emoji,
                                    style=discord.ButtonStyle.danger if action == "trash" else other, row=0))
    for i, f in enumerate((p.get("folders") or [])[:3]):
        if f != target:
            v.add_item(ActionButton("f", n, i, label=f[:80], emoji="📂", row=1))
    if p.get("new_folder"):
        v.add_item(ActionButton("nf", n, label=f"Créer « {p['new_folder']} »"[:80], emoji="➕", row=1))
    inv = p.get("invite")
    if inv and not inv.get("cancelled"):
        current = p.get("rsvp")
        for idx, (key, label, emoji, style) in enumerate((("accept", "Accepter", "✅", discord.ButtonStyle.success),
                                                           ("maybe", "Peut-être", "🤔", other),
                                                           ("decline", "Refuser", "❌", discord.ButtonStyle.danger))):
            v.add_item(ActionButton("rsvp", n, idx, label=label + (" (choisi)" if current == key else ""), emoji=emoji,
                                    style=star if current == key else style, row=2))
    opts = category_options(all_folders or [])
    if opts:
        v.add_item(FolderSelect(n, "cat", opts, row=3))
    v.add_item(MenuSelect(n, menu_options(p), row=4))
    return v


def reply_card_view(n: int, p: dict, all_folders: list[str] | None = None) -> discord.ui.View:
    """Carte d'un mail avec brouillon. Ligne 1 : Envoyer, Modifier, Autre version, Consigne, à un / à tous.
    Ligne 2 : réponses rapides (ou invitation). Ligne 3 : Garder, Supprimer, dossiers. Puis les deux menus."""
    v = discord.ui.View(timeout=None)
    other = discord.ButtonStyle.secondary
    v.add_item(ActionButton("send", n, label="Envoyer", emoji="📤", style=discord.ButtonStyle.success, row=0))
    v.add_item(ActionButton("edit", n, label="Modifier", emoji="✏️", row=0))
    v.add_item(ActionButton("redo", n, label="Autre version", emoji="🔄", row=0))
    v.add_item(ActionButton("instr", n, label="Consigne", emoji="💬", row=0))
    if p.get("others"):
        if p.get("reply_all"):
            v.add_item(ActionButton("one", n, label="À l'expéditeur seul", emoji="👤", row=0))
        else:
            v.add_item(ActionButton("all", n, label=f"À tous ({len(p['others']) + 1})", emoji="👥", row=0))
    inv = p.get("invite")
    if inv and not inv.get("cancelled"):
        current = p.get("rsvp")
        for idx, (key, label, emoji, style) in enumerate((("accept", "Accepter", "✅", discord.ButtonStyle.success),
                                                           ("maybe", "Peut-être", "🤔", other),
                                                           ("decline", "Refuser", "❌", discord.ButtonStyle.danger))):
            v.add_item(ActionButton("rsvp", n, idx, label=label + (" (choisi)" if current == key else ""), emoji=emoji,
                                    style=discord.ButtonStyle.primary if current == key else style, row=1))
    else:
        for i, q in enumerate((p.get("quick_replies") or [])[:3]):
            v.add_item(ActionButton("qr", n, i, label=q[:80], emoji="↪️", row=1))
    v.add_item(ActionButton("keep", n, label="Garder", emoji="📥", row=2))
    v.add_item(ActionButton("trash", n, label="Supprimer", emoji="🗑️", style=discord.ButtonStyle.danger, row=2))
    for i, f in enumerate((p.get("folders") or [])[:3]):
        v.add_item(ActionButton("f", n, i, label=f[:80], emoji="📂", row=2))
    opts = category_options(all_folders or [])
    if opts:
        v.add_item(FolderSelect(n, "cat", opts, row=3))
    v.add_item(MenuSelect(n, menu_options(p), row=4))
    return v


def subfolders_view(n: int, items: list[str]) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    opts = [discord.SelectOption(label=(f if "/" not in f else "↳ " + f.split("/", 1)[1])[:100], value=f[:100])
            for f in items]
    v.add_item(FolderSelect(n, "sub", opts, placeholder="Choisis le dossier…"))
    return v


class AgentMailBot(discord.Client):
    def __init__(self, state: State):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.guild_reactions = True
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.state = state
        self.gmail = Gmail()
        self.actions = GmailActions(self.gmail)
        self.lock = asyncio.Lock()  # une action Gmail à la fois
        self.last_error_alert = 0.0
        self.buttons_added = False
        self.handled: dict[int, float] = {}
        self.poll_failures = 0
        self.recovered = False

    # ---------- démarrage ----------

    async def setup_hook(self) -> None:
        self.add_dynamic_items(ActionButton, MenuSelect, FolderSelect, LotSelect, SweepSelect)
        asyncio.create_task(self.poll_loop())
        asyncio.create_task(self.reminder_loop())
        asyncio.create_task(self.dashboard_loop())

    async def on_ready(self) -> None:
        log.info("Connecté à Discord en tant que %s", self.user)
        if not self.buttons_added:
            self.buttons_added = True
            try:
                await self.archive_old_threads()  # plus de fils de service : tout arrive dans le salon
            except Exception:
                log.exception("Archivage des anciens fils de service")
            for p in self.state.open_posts():
                if p["status"] != "done":
                    await self.refresh(p["n"])  # remet les boutons sur les mails encore ouverts
            for p in self.state.open_posts():  # invitations .ics des mails arrivés avant cette version
                try:
                    await self.ensure_invite(p)
                except Exception:
                    log.exception("Invitation du mail #%d", p["n"])

    def channel(self) -> discord.TextChannel:
        return self.get_channel(config.DISCORD_CHANNEL_ID)

    def mention(self) -> discord.AllowedMentions:
        return discord.AllowedMentions(users=[discord.Object(config.OWNER_USER_ID)], everyone=False, roles=False)

    async def alert_now(self, text: str) -> None:
        ch = self.channel()
        if ch:
            await ch.send(text)

    async def alert(self, text: str) -> None:
        if time.time() - self.last_error_alert < 3600:
            return
        self.last_error_alert = time.time()
        ch = self.channel()
        if ch:
            await ch.send(f"⚠️ {text}")

    # ---------- détection des mails ----------

    async def poll_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.poll_once()
                if self.poll_failures >= 3:
                    await self.alert_now(f"✅ La vérification des mails refonctionne (après {self.poll_failures} échecs).")
                self.poll_failures = 0
            except Exception as e:
                self.poll_failures += 1
                log.exception("Erreur pendant la vérification (échec %d d'affilée)", self.poll_failures)
                # Un délai réseau isolé (Google, Discord) est normal : rien n'est perdu, on réessaie dans 2 min.
                # On ne te dérange que si ça dure (3 échecs d'affilée, soit environ 6 minutes).
                if self.poll_failures == 3:
                    await self.alert(f"Vérification des mails en échec depuis ~{3 * config.POLL_SECONDS // 60} min "
                                     f"({type(e).__name__}). Je continue d'essayer ; rien n'est perdu.")
            await asyncio.sleep(config.POLL_SECONDS)

    async def poll_once(self) -> None:
        ch = self.channel()
        if ch is None:
            log.error("Salon %s introuvable : vérifie DISCORD_CHANNEL_ID et les permissions du bot", config.DISCORD_CHANNEL_ID)
            return
        if not self.recovered:
            self.recovered = True
            await asyncio.to_thread(pipeline.startup_recovery, self.gmail, self.state)
        batch = await asyncio.to_thread(pipeline.next_batch, self.gmail, self.state)
        posted = 0
        for mid in batch:
            try:
                async with self.lock:
                    post = await asyncio.to_thread(pipeline.process, self.gmail, self.actions, self.state, mid, False)
            except Exception as e:
                # Un mail en échec ne bloque pas les autres : il est retenté au passage suivant (3 essais max).
                log.exception("Erreur sur le mail %s", mid)
                if not pipeline.requeue_failed(self.state, mid):
                    await self.alert(f"Un mail n'a pas pu être traité après 3 essais ({type(e).__name__}). "
                                     f"[Le voir](<{mail_link(mid)}>)")
                continue
            if post is None:
                continue
            if post.get("auto_action"):
                await self.auto_handle(post)
                continue
            if post.get("lot"):
                await self.add_to_lot(post)
                continue
            await self.post_mail(post)
            posted += 1
        try:
            await self.check_replies()
        except Exception:
            log.exception("Détection des réponses envoyées (réessai au prochain passage)")
        try:
            await self.check_sent_invites()
        except Exception:
            log.exception("Détection des rendez-vous envoyés")
        if batch:
            log.info("Passage terminé : %d examiné(s), %d posté(s), %.3f $ dépensés aujourd'hui", len(batch), posted, llm.spent_today())

    async def folder_list(self) -> list[str]:
        """Tous tes dossiers Gmail (liste gardée 10 minutes par gmail_client), sans le dossier des écartés."""
        try:
            return [f for f in await asyncio.to_thread(self.actions.user_folders) if f != config.FILTERED_FOLDER]
        except Exception:
            log.warning("Liste des dossiers indisponible")
            return []

    async def post_mail(self, post: dict) -> None:
        """Poste la carte d'un mail dans le salon (avec ta mention). Pas de fil : il s'ouvre seulement si besoin."""
        ch = self.channel()
        n = self.state.next_number()
        data = {**post, "new_folder": self.state.get(f"newfolder:{post['gmail_id']}")}
        ping = needs_you(post)
        msg = await ch.send(card_content(n, data, ping), embed=card_embed(n, data),
                            view=card_view(n, data, await self.folder_list()),
                            allowed_mentions=self.mention() if ping else discord.AllowedMentions.none())
        self.state.add_post(
            n=n, discord_id=str(msg.id), gmail_id=post["gmail_id"], sender=post["sender"],
            sender_name=post["sender_name"], subject=post["subject"], state=post["state"],
            advice=post["advice"], folders=post["folders"], draft_id=post["draft_id"],
            draft_msg_id=post["draft_msg_id"], tu=None if post["tu"] is None else int(post["tu"]),
            thread_id=post.get("thread_id"),
            summary=post["summary"], advice_reason=post["advice_reason"], reply_hint=post["reply_hint"],
            sensitive=int(post["sensitive"]),
        )
        self.state.set(f"tname:{n}", thread_title(post["sender_name"], post["sender"], post.get("from_label") or "",
                                                  post.get("short_title") or "", post["subject"]))
        self.state.set(f"others:{n}", json.dumps(post.get("others") or []))
        if post.get("draft_text"):
            self.state.log_draft(n, post["sender"], post["subject"], proposed=post["draft_text"])
            self.state.set(f"drafttext:{n}", post["draft_text"])
        if post.get("quick_replies"):
            self.state.set(f"qr:{n}", json.dumps(post["quick_replies"], ensure_ascii=False))
        if post.get("event"):
            self.state.set(f"event:{n}", json.dumps(post["event"]))
        if post.get("attachments"):
            self.state.set(f"att:{n}", json.dumps(post["attachments"]))
        if post.get("invite"):
            self.state.set(f"invite_in:{n}", json.dumps(post["invite"]))
        self.state.set(f"kind:{n}", post.get("kind") or "autre")
        if post.get("unsub"):
            self.state.set(f"unsubinfo:{n}", json.dumps(post["unsub"]))
        if post.get("relance"):
            self.state.set(f"relance:{n}", "1")
        pk = post.get("kind") if post.get("kind") in learn.PERISH_DAYS else None
        if pk:
            learn.schedule_perish(self.state, post["gmail_id"], post["sender"], post["subject"], pk)
            self.state.set(f"perishn:{post['gmail_id']}", str(n))
        try:
            if post.get("event") and self.state.get("auto_cal"):
                await self.add_to_calendar(self.state.post_by_number(n), auto=True)
            inv = post.get("invite")
            if inv and not inv.get("cancelled") and self.is_trusted_inviter(post, inv):
                await self.answer_invite(None, self.state.post_by_number(n), "accept", auto=True)
        except Exception:
            log.exception("Agenda ou invitation du mail #%d", n)

    async def existing_thread(self, post: dict):
        """Fil déjà ouvert sous la carte du mail, sinon None (n'en crée jamais)."""
        try:
            msg = await self.channel().fetch_message(int(post["discord_id"]))
        except discord.HTTPException:
            return None
        return msg.thread

    async def note(self, post: dict, text: str) -> None:
        """Compte rendu dans le fil du mail, seulement s'il existe déjà (la carte suffit sinon)."""
        th = await self.existing_thread(post)
        if th is not None:
            await th.send(text, allowed_mentions=discord.AllowedMentions.none())

    async def tell(self, post: dict, text: str, interaction=None, view: discord.ui.View | None = None) -> None:
        """Message pour toi seul sous la carte quand tu viens de cliquer (pas de fil, pas de notification) ;
        sinon dans le fil du mail."""
        followup = getattr(interaction, "followup", None) if interaction is not None else None
        if followup is None:
            await self.thread_reply(post, text, view=view)
            return
        parts = chunks(text)
        for i, part in enumerate(parts):
            kw = {"view": view} if view is not None and i == len(parts) - 1 else {}
            await followup.send(part, ephemeral=True, **kw)

    # ---------- lots de mails sans intérêt (pubs, newsletters…) ----------

    def lot(self, k: int) -> dict | None:
        return json.loads(self.state.get(f"lot:{k}") or "null")

    def save_lot(self, k: int, lot: dict) -> None:
        self.state.set(f"lot:{k}", json.dumps(lot, ensure_ascii=False))

    async def add_to_lot(self, post: dict) -> None:
        """Ajoute un mail sans intérêt à la carte « lot » en cours (une par heure, LOT_MAX mails au plus), sans mention."""
        ch = self.channel()
        item = {key: post.get(key) for key in ("gmail_id", "sender", "sender_name", "subject", "reason", "unsub", "kind")}
        item["status"] = "open"
        if post.get("kind") in learn.PERISH_DAYS:
            learn.schedule_perish(self.state, post["gmail_id"], post["sender"], post["subject"], post["kind"])
        k = int(self.state.get("lot_open") or 0)
        lot = self.lot(k) if k else None
        if (lot is None or lot.get("done") or time.time() - lot["created"] > LOT_WINDOW
                or len(lot_open_items(lot)) >= LOT_MAX):
            k = int(self.state.get("lot_counter") or 0) + 1
            self.state.set("lot_counter", str(k))
            lot = {"created": int(time.time()), "items": [item]}
            msg = await ch.send(embed=text_embed(lot_render(k, lot), CARD_COLORS["lot"]),
                                view=lot_view(k, lot) or discord.utils.MISSING,
                                allowed_mentions=discord.AllowedMentions.none())
            lot["discord_id"] = str(msg.id)
            self.save_lot(k, lot)
            self.state.set("lot_open", str(k))
            ids = json.loads(self.state.get("lot_ids") or "[]")
            self.state.set("lot_ids", json.dumps((ids + [k])[-100:]))
            log.info("Lot #%d créé (%s)", k, post["sender"])
            return
        lot["items"].append(item)
        self.save_lot(k, lot)
        await self.refresh_lot(k)

    async def refresh_lot(self, k: int) -> None:
        lot = self.lot(k)
        ch = self.channel()
        if not lot or ch is None or not lot.get("discord_id"):
            return
        try:
            msg = await ch.fetch_message(int(lot["discord_id"]))
            if lot.get("done"):
                await msg.edit(content=lot_render(k, lot), embed=None, view=None)
            else:
                await msg.edit(content=None, embed=text_embed(lot_render(k, lot), CARD_COLORS["lot"]), view=lot_view(k, lot))
        except discord.NotFound:
            if not lot.get("done"):  # carte supprimée à la main : le lot est clos, sans toucher à Gmail
                lot.update(done=True, done_at=int(time.time()), cleaned=True)
                self.save_lot(k, lot)
        except discord.HTTPException:
            log.warning("Carte du lot #%d non mise à jour", k)

    def close_lot_if_empty(self, lot: dict) -> None:
        if not lot_open_items(lot) and not lot.get("done"):
            lot.update(done=True, done_at=int(time.time()))

    async def handle_lot(self, k: int, action: str) -> None:
        """« Tout supprimer » ou « Tout garder » : appliqué à chaque mail encore dans ta boîte de réception."""
        lot = self.lot(k)
        if not lot or lot.get("done"):
            return
        senders = set()
        for _, it in lot_open_items(lot):
            mid = it["gmail_id"]
            try:
                msg = await asyncio.to_thread(self.gmail.get_message, mid)
                labels = set(msg.get("labelIds", []))
                if "INBOX" not in labels or "TRASH" in labels:
                    it["status"] = "gone"  # déjà rangé ou supprimé ailleurs (Outlook) : on n'y touche pas
                    continue
                async with self.lock:
                    if action == "trash":
                        await asyncio.to_thread(self.actions.trash, mid)
                    else:
                        await asyncio.to_thread(self.actions.keep_seen, mid)
            except Exception:
                log.exception("Lot #%d : mail %s non traité", k, mid)
                continue  # reste dans le lot : un nouveau clic le retentera
            it["status"] = action
            self.state.record_decision(0, it["sender"], "Corbeille", learn.action_label(action), "inutile", False,
                                       kind=it.get("kind") or "pub")
            if action == "trash":
                learn.count_unwanted(self.state, it["sender"], it.get("unsub"))
            senders.add(it["sender"])
        self.close_lot_if_empty(lot)
        self.save_lot(k, lot)
        await self.refresh_lot(k)
        log.info("Lot #%d : %s", k, action)
        for s in senders:
            try:
                await self.maybe_offer_autonomy(s)
            except Exception:
                log.exception("Proposition d'autonomie")

    async def on_lot_out(self, interaction: discord.Interaction, k: int, indexes: list[int]) -> None:
        """Les mails choisis quittent le lot : chacun est trié normalement et reçoit sa propre carte."""
        if interaction.user.id != config.OWNER_USER_ID:
            await interaction.response.send_message("Réservé au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer()
        lot = self.lot(k)
        if not lot or lot.get("done"):
            return
        picked = [lot["items"][i] for i in indexes if 0 <= i < len(lot["items"])
                  and lot["items"][i].get("status", "open") == "open"]
        for it in picked:
            it["status"] = "out"
        self.close_lot_if_empty(lot)
        self.save_lot(k, lot)
        await self.refresh_lot(k)
        for it in picked:
            try:
                async with self.lock:
                    post = await asyncio.to_thread(pipeline.process, self.gmail, self.actions, self.state,
                                                   it["gmail_id"], False, True)
            except Exception:
                log.exception("Lot #%d : mail %s non trié", k, it["gmail_id"])
                continue
            if post:
                post.pop("auto_action", None)
                await self.post_mail(post)

    def thread_name(self, post: dict) -> str:
        name = self.state.get(f"tname:{post['n']}")
        return name or thread_title(post.get("sender_name") or "", post.get("sender") or "", subject=post.get("subject") or "")

    def post_data(self, post: dict) -> dict:
        data = dict(post)
        n = post["n"]
        data["tu"] = None if post.get("tu") is None else bool(post["tu"])
        data["sensitive"] = bool(post.get("sensitive"))
        data["event"] = json.loads(self.state.get(f"event:{n}") or "null")
        data["cal_added"] = bool(self.state.get(f"cal:{n}"))
        data["attachments"] = json.loads(self.state.get(f"att:{n}") or "[]")
        data["invite"] = json.loads(self.state.get(f"invite_in:{n}") or "null")
        data["rsvp"] = self.state.get(f"rsvp:{n}")
        data["rsvp_auto"] = bool(self.state.get(f"rsvpauto:{n}"))
        data["relance"] = bool(self.state.get(f"relance:{n}"))
        data["new_folder"] = self.state.get(f"newfolder:{post['gmail_id']}")
        data["draft_text"] = self.state.get(f"drafttext:{n}")
        data["others"] = json.loads(self.state.get(f"others:{n}") or "[]")
        data["reply_all"] = self.state.get(f"replyall:{n}") == "1"
        data["quick_replies"] = json.loads(self.state.get(f"qr:{n}") or "[]")
        data["writing"] = bool(self.state.get(f"writing:{n}"))
        return data

    async def others_for(self, post: dict) -> list[str]:
        raw = self.state.get(f"others:{post['n']}")
        if raw is not None:
            return json.loads(raw)
        msg = await asyncio.to_thread(self.gmail.get_message, post["gmail_id"])
        others = self.actions.other_recipients(msg)
        self.state.set(f"others:{post['n']}", json.dumps(others))
        return others

    def reply_all_for(self, post: dict) -> bool:
        return self.state.get(f"replyall:{post['n']}") == "1"

    async def ensure_invite(self, post: dict) -> None:
        n = post["n"]
        if self.state.get(f"invite_in:{n}") is not None:
            return
        atts = json.loads(self.state.get(f"att:{n}") or "[]")
        if not any(a["name"].lower().endswith(".ics") for a in atts):
            return
        msg = await asyncio.to_thread(self.gmail.get_message, post["gmail_id"])
        inv = await asyncio.to_thread(calendar_invite, self.gmail, msg)
        self.state.set(f"invite_in:{n}", json.dumps(inv))
        if inv:
            await self.refresh(n)  # la carte affiche Accepter / Peut-être / Refuser

    def is_trusted_inviter(self, post: dict, inv: dict) -> bool:
        """Famille (GREETINGS) et adresses de AUTO_ACCEPT_INVITES_FROM (vide par défaut)."""
        if pipeline.greeting_for(post["sender"], post.get("sender_name") or ""):
            return True
        for addr in (post["sender"], inv.get("organizer_email") or ""):
            if addr and pipeline.rule_match(addr, config.AUTO_ACCEPT_INVITES_FROM):
                return True
        return False

    async def answer_invite(self, interaction, post: dict, answer: str, auto: bool = False) -> None:
        inv = json.loads(self.state.get(f"invite_in:{post['n']}") or "null")
        if not inv:
            await self.thread_reply(post, "Pas d'invitation dans ce mail.")
            return
        try:
            result, link = await asyncio.to_thread(respond_invite, self.gmail, inv, answer)
        except Exception as e:
            log.exception("Réponse à l'invitation #%d", post["n"])
            hint = (" L'autorisation Google n'inclut peut-être pas l'agenda : relance `node autoriser.mjs`."
                    if "403" in str(e) or "insufficient" in str(e).lower() else "")
            await self.thread_reply(post, f"⚠️ Réponse non enregistrée ({type(e).__name__}).{hint}")
            return
        self.state.set(f"rsvp:{post['n']}", answer)
        if auto:
            self.state.set(f"rsvpauto:{post['n']}", "1")
        word = {"accept": "✅ Acceptée", "maybe": "🤔 Réponse « peut-être » enregistrée", "decline": "❌ Refusée"}[answer]
        msg = interaction.message if interaction is not None else None
        if msg is not None and str(msg.id) != str(post["discord_id"]):  # ancienne carte d'invitation dans un fil
            try:
                await msg.edit(view=rsvp_view(post["n"], answer))
            except discord.HTTPException:
                pass
        await self.refresh(post["n"])  # la carte montre la réponse choisie
        if result == "imported" and not auto:
            # Seul cas où il faut agir : l'organisateur n'a pas été prévenu.
            await self.thread_reply(post, f"{word} : ajoutée à ton agenda Google. ⚠️ Elle n'y était pas encore, donc "
                                          f"{inv['organizer']} n'a pas été prévenu automatiquement : réponds-lui avec "
                                          f"✏️ Répondre si besoin." + (f" [Voir](<{link}>)" if link else ""), ping=False)

    async def add_to_calendar(self, post: dict, auto: bool = False) -> None:
        ev = json.loads(self.state.get(f"event:{post['n']}") or "null")
        if not ev:
            await self.thread_reply(post, "Pas de rendez-vous détecté dans ce mail.")
            return
        if self.state.get(f"cal:{post['n']}"):
            await self.thread_reply(post, "Déjà ajouté à ton agenda.")
            return
        desc = f"Ajouté par l'agent mail depuis le mail de {post['sender_name']} : {post['subject']}\n{mail_link(post['gmail_id'])}"
        try:
            link = await asyncio.to_thread(create_calendar_event, self.gmail, ev, desc)
        except Exception as e:
            log.exception("Agenda #%d", post["n"])
            hint = (" L'autorisation Google n'inclut peut-être pas l'agenda : relance `node autoriser.mjs` sur ton PC "
                    "puis remplace secrets/token.json." if "403" in str(e) or "insufficient" in str(e).lower() else "")
            await self.thread_reply(post, f"⚠️ Impossible d'ajouter à l'agenda ({type(e).__name__}).{hint}")
            return
        self.state.set(f"cal:{post['n']}", "1")
        await self.refresh(post["n"])  # la carte affiche « ✅ dans l'agenda »
        await self.note(post, f"📅 {'Ajouté seul' if auto else 'Ajouté'} à ton agenda : **{ev['title']}**, "
                              f"{fmt_event(ev)}." + (f" [Voir](<{link}>)" if link else ""))

    async def check_sent_invites(self) -> None:
        """Repère tes mails envoyés qui fixent un rendez-vous et propose d'envoyer l'invitation (sur ton clic)."""
        sid = self.state.get("sent_history_id")
        if sid is None:
            self.state.set("sent_history_id", await asyncio.to_thread(self.gmail.current_history_id))
            return
        try:
            ids, latest = await asyncio.to_thread(self.gmail.history_since, sid, "SENT")
        except HistoryExpired:
            self.state.set("sent_history_id", await asyncio.to_thread(self.gmail.current_history_id))
            return
        self.state.set("sent_history_id", latest)
        ch = self.channel()
        for mid in ids:
            if self.state.get(f"sentseen:{mid}"):
                continue
            self.state.set(f"sentseen:{mid}", "1")
            try:
                msg = await asyncio.to_thread(self.gmail.get_message, mid)
            except Exception:
                continue
            if "DRAFT" in msg.get("labelIds", []) or "SENT" not in msg.get("labelIds", []):
                continue
            to_all = [a for a in (self.actions.other_recipients(msg) +
                                  [x.strip().lower() for x in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", header(msg, "To"))])
                      if a != config.MY_EMAIL]
            attendees = list(dict.fromkeys(to_all))
            subject, body = header(msg, "Subject"), clean_body(msg, max_chars=2000)
            if not attendees or not RDV_HINT.search(f"{subject}\n{body}"):
                continue
            try:
                ev = await asyncio.to_thread(llm.sent_event, mid, ", ".join(attendees), subject, body)
            except llm.BudgetExceeded:
                return
            except Exception:
                log.exception("Détection de rendez-vous dans l'envoi %s", mid)
                continue
            if not ev or ch is None:
                continue
            k = int(self.state.get("invite_counter") or 0) + 1
            self.state.set("invite_counter", str(k))
            self.state.set(f"invite:{k}", json.dumps({"event": ev, "attendees": attendees, "subject": subject,
                                                       "gmail_id": mid}))
            await self.service_send("agenda", f"📅 **Invitation à envoyer ?**\nTu viens d'écrire à {', '.join(attendees)} : « {subject[:100]} »\n"
                          f"Rendez-vous détecté : **{ev['title']}**, {fmt_event(ev)}\n"
                          f"Un clic sur 📨 crée l'événement dans ton agenda et Google envoie l'invitation à "
                          f"{'ces personnes' if len(attendees) > 1 else 'cette personne'}.",
                          view=invite_view(k))
            log.info("Invitation proposée (%s)", ev["title"])

    async def handle_invite(self, interaction: discord.Interaction, k: int, accept: bool) -> None:
        raw = self.state.get(f"invite:{k}")
        msg = interaction.message
        if raw is None or self.state.get(f"invite_done:{k}"):
            await interaction.followup.send("Déjà traité.", ephemeral=True)
            return
        data = json.loads(raw)
        self.state.set(f"invite_done:{k}", "1")
        if not accept:
            if msg:
                await msg.edit(content=msg.content + "\n✖️ Ignoré.", view=None)
            return
        ev = data["event"]
        desc = f"Invitation envoyée par {config.MY_NAME or 'Victor'} · « {data['subject']} »"
        try:
            await asyncio.to_thread(create_calendar_event, self.gmail, ev, desc, data["attendees"])
        except Exception as e:
            self.state.set(f"invite_done:{k}", "")
            log.exception("Invitation %d", k)
            hint = (" L'autorisation Google n'inclut peut-être pas l'agenda : relance `node autoriser.mjs`."
                    if "403" in str(e) or "insufficient" in str(e).lower() else "")
            await interaction.followup.send(f"⚠️ Invitation non envoyée ({type(e).__name__}).{hint}", ephemeral=True)
            return
        if msg:
            await msg.edit(content=msg.content + f"\n✅ **Invitation envoyée** à {', '.join(data['attendees'])}.", view=None)
        log.info("Invitation %d envoyée", k)

    async def save_edited_draft(self, n: int, text: str) -> None:
        post = self.state.post_by_number(n)
        if not post or not post.get("draft_id"):
            return
        try:
            msg = await asyncio.to_thread(self.gmail.get_message, post["gmail_id"])
            family = pipeline.is_family(post["sender"], post.get("sender_name") or "")
            plain, html = pipeline.with_signature(text.strip(), family)
            async with self.lock:
                did, dmid = await asyncio.to_thread(self.actions.update_draft, post["draft_id"], msg, plain, html,
                                                    self.reply_all_for(post))
            self.state.update_post(n, draft_id=did, draft_msg_id=dmid)
            self.state.log_draft(n, post["sender"], post["subject"], instruction="(modifié à la main)")
            await self.show_draft(self.state.post_by_number(n), "✏️ Brouillon modifié")
        except Exception as e:
            log.exception("Modification directe du brouillon #%d", n)
            await self.thread_reply(post, f"⚠️ Modification non enregistrée ({type(e).__name__}).")

    async def post_thread(self, post: dict) -> discord.Thread:
        ch = self.channel()
        msg = await ch.fetch_message(int(post["discord_id"]))
        if msg.thread is None:
            return await msg.create_thread(name=self.thread_name(post), auto_archive_duration=10080)
        return msg.thread

    async def send_attachments(self, post: dict) -> None:
        atts = json.loads(self.state.get(f"att:{post['n']}") or "[]")
        if not atts:
            await self.thread_reply(post, "Pas de pièce jointe dans ce mail.")
            return
        limit = config.ATTACH_MAX_MB * 1_048_576
        files, too_big = [], []
        for a in atts[:10]:
            if a["size"] > limit:
                too_big.append(a)
                continue
            try:
                data = await asyncio.to_thread(get_attachment, self.gmail, post["gmail_id"], a["id"])
                files.append(discord.File(io.BytesIO(data), filename=a["name"][:100]))
            except Exception:
                log.exception("Pièce jointe %s du mail #%d", a["name"], post["n"])
                too_big.append(a)
        th = await self.post_thread(post)
        if files:
            await th.send(f"📎 {len(files)} pièce(s) jointe(s) :", files=files)
        if too_big or len(atts) > 10:
            rest = too_big + atts[10:]
            await th.send("Non affichées ici (trop lourdes ou illisibles), ouvre-les dans Outlook : "
                          + ", ".join(f"{a['name']} ({human_size(a['size'])})" for a in rest),
                          view=outlook_view() or discord.utils.MISSING)

    async def side_thread(self, key: str, title: str | None = None) -> discord.Thread | None:
        """Fil permanent d'un service, recréé s'il a disparu. Victor y est ajouté pour le voir dans sa liste."""
        ch = self.channel()
        if ch is None:
            return None
        tid = self.state.get(f"side:{key}")
        if tid:
            try:
                th = self.get_channel(int(tid)) or await self.fetch_channel(int(tid))
                if isinstance(th, discord.Thread):
                    return th
            except discord.HTTPException:
                pass
        title = title or SERVICES.get(key, key)
        th = await ch.create_thread(name=title[:90], type=discord.ChannelType.public_thread, auto_archive_duration=10080)
        try:
            await th.add_user(discord.Object(config.OWNER_USER_ID))
        except discord.HTTPException:
            log.warning("Impossible d'ajouter Victor au fil %s", title)
        self.state.set(f"side:{key}", str(th.id))
        return th

    async def service_send(self, key: str, text: str, view: discord.ui.View | None = None, ping: bool = False):
        """Poste un message de service directement dans le salon (plus de fils de service).
        Sans mention sauf ping=True (réservé au briefing du matin et au bilan du soir).
        Briefing, bilan et grand ménage arrivent dans un cadre coloré (texte simple s'ils sont trop longs).
        Les messages sont retirés par le nettoyage une fois lus et sans bouton en attente."""
        ch = self.channel()
        if ch is None:
            return None
        sent = json.loads(self.state.get("svc_msgs") or "[]")
        if key in CARD_COLORS and len(text) <= 3900:
            first = text.partition("\n")[0]
            content = f"<@{config.OWNER_USER_ID}> {first}" if ping else None  # la notification montre la 1re ligne
            last = await ch.send(content, embed=text_embed(text, CARD_COLORS[key], titled=not ping),
                                 allowed_mentions=self.mention() if ping else discord.AllowedMentions.none(),
                                 **({"view": view} if view else {}))
            sent.append({"id": str(last.id), "at": int(time.time()), "key": key, "view": bool(view)})
            self.state.set("svc_msgs", json.dumps(sent[-300:]))
            return last
        parts = chunks((f"<@{config.OWNER_USER_ID}> " if ping else "") + text)
        last = None
        for i, part in enumerate(parts):
            kw = {"view": view} if view and i == len(parts) - 1 else {}
            last = await ch.send(part, allowed_mentions=self.mention() if ping and i == 0 else discord.AllowedMentions.none(), **kw)
            sent.append({"id": str(last.id), "at": int(time.time()), "key": key, "view": bool(kw)})
        self.state.set("svc_msgs", json.dumps(sent[-300:]))
        return last

    def waiting_offers(self) -> list[dict]:
        """Messages de service avec des boutons pas encore utilisés (propositions en attente de ta réponse)."""
        return [m for m in json.loads(self.state.get("svc_msgs") or "[]")
                if m.get("view") and not m.get("answered") and m.get("key") not in ("briefing", "report")]

    def mark_answered(self, message: discord.Message | None) -> None:
        if message is None:
            return
        sent = json.loads(self.state.get("svc_msgs") or "[]")
        for m in sent:
            if m["id"] == str(message.id):
                m["answered"] = True
        self.state.set("svc_msgs", json.dumps(sent))

    async def archive_old_threads(self) -> None:
        """Supprime une fois pour toutes les 5 anciens fils de service (à la demande de Victor : ils ne servent plus).
        Sans le droit « Gérer les fils », ils sont seulement archivés. Leurs lignes « a commencé un fil » sont
        retirées ensuite par sweep_channel."""
        if self.state.get("side_purged"):
            return
        self.state.set("side_purged", "1")
        for key in SERVICES:
            tid = self.state.get(f"side:{key}")
            if not tid:
                continue
            try:
                th = self.get_channel(int(tid)) or await self.fetch_channel(int(tid))
            except discord.HTTPException:
                continue  # déjà supprimé
            if not isinstance(th, discord.Thread):
                continue
            try:
                await th.delete()
                self.state.set(f"side:{key}", "")
                log.info("Ancien fil de service %s supprimé", key)
            except discord.HTTPException:
                log.warning("Ancien fil %s non supprimé (droit « Gérer les fils » ?) : archivé", key)
                try:
                    if not th.archived:
                        await th.edit(archived=True)
                except discord.HTTPException:
                    pass

    def known_messages(self) -> set[str]:
        """Messages du salon gérés ailleurs : cartes de mails (tous statuts), lots, propositions en attente."""
        known = {str(r[0]) for r in self.state.db.execute("SELECT discord_id FROM posts").fetchall()}
        for k in json.loads(self.state.get("lot_ids") or "[]"):
            lot = self.lot(k)
            if lot and lot.get("discord_id"):
                known.add(str(lot["discord_id"]))
        known |= {m["id"] for m in json.loads(self.state.get("svc_msgs") or "[]")}
        if self.state.get("dash_id"):
            known.add(self.state.get("dash_id"))  # le tableau de bord
        return known

    async def sweep_channel(self, ch) -> int:
        """Retire du salon les autres messages du bot devenus inutiles après CLEANUP_HOURS : alertes, réponses
        aux commandes, lignes « a commencé un fil ». Jamais les cartes, lots ni propositions (gérés à part),
        ni tes propres messages."""
        if self.user is None or not hasattr(ch, "history"):
            return 0
        known = self.known_messages()
        cutoff = time.time() - config.CLEANUP_HOURS * 3600
        removed = 0
        async for m in ch.history(limit=200):
            if str(m.id) in known or m.author.id != self.user.id or m.created_at.timestamp() > cutoff:
                continue
            if m.pinned:
                continue
            try:
                await m.delete()
                removed += 1
            except discord.HTTPException:
                pass  # ligne système non supprimable sans droit : on la laisse
        if removed:
            log.info("Nettoyage : %d ancien(s) message(s) du bot retiré(s) du salon", removed)
        return removed

    async def evening_report(self) -> None:
        """Bilan du soir : un seul message dans le salon, avec une mention seulement s'il y a quelque chose à voir."""
        day = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
        # D'abord les propositions du jour (sans mention) : le bilan, posté après, les récapitule.
        try:
            await self.propose_unsubscribes()
        except Exception:
            log.exception("Propositions de désinscription")
        sunday = datetime.now(ZoneInfo(config.TIMEZONE)).weekday() == 6
        if sunday:
            try:
                await self.propose_style_rules()
            except llm.BudgetExceeded:
                pass
            except Exception:
                log.exception("Propositions de style")
        r = llm.cost_report(day)
        lines = [f"🌙 **Bilan du {day[8:]}/{day[5:7]}**",
                 f"💰 {r['day']:.2f} $ aujourd'hui (budget {config.DAILY_BUDGET_USD:.2f} $) · {r['month']:.2f} $ ce mois-ci"]
        items = self.state.filtered(day)
        if items:
            self.state.set("digest_last", json.dumps(items, ensure_ascii=False))
            lines.append(f"\n🤖 **Fait sans toi** ({len(items)}) : autonomie, règles de blocage, mails périmés")
            for i, it in enumerate(items, 1):
                lines.append(f"{i}. {it['sender']} · {it['subject'][:70]} — {it['reason']}")
            lines.append("Écris dans le salon « retiens 3 » (toujours retenir cet expéditeur), « bloque 3 » "
                         "(ses prochains mails à la corbeille) ou « annule 3 » (défaire une action 🤖).")
        else:
            lines.append("🤖 Rien fait sans toi aujourd'hui.")
        ch = self.channel()
        offers = self.waiting_offers()
        if offers and ch is not None:
            lines.append(f"\n🔔 **{len(offers)} proposition(s) attendent ta réponse** :")
            for m in offers[-10:]:
                lines.append(f"• [{OFFER_LABELS.get(m.get('key'), 'Proposition')}]"
                             f"(<https://discord.com/channels/{ch.guild.id}/{ch.id}/{m['id']}>)")
        pending = [p for p in self.state.open_posts() if p["status"] != "replied"]
        if pending:
            lines.append(f"\n📬 {len(pending)} mail(s) encore en attente dans le salon.")
        if sunday:
            lines.append("\n" + learn.progress_report(self.state))
        await self.service_send("report", "\n".join(lines), ping=bool(items or offers))

    async def on_filtered_command(self, message: discord.Message) -> None:
        m = re.fullmatch(r"(retiens|retenir|garde|bloque|bloquer|annule)\s+#?(\d+)", message.content.strip().lower())
        items = json.loads(self.state.get("digest_last") or "[]")
        if not m or not items:
            await message.channel.send("Écris « retiens 3 » ou « bloque 3 » (numéro de la liste du soir).")
            return
        k = int(m.group(2))
        if not 1 <= k <= len(items):
            await message.channel.send(f"Numéro {k} hors de la liste (1 à {len(items)}).")
            return
        it = items[k - 1]
        if m.group(1) == "annule":
            if not it.get("auto"):
                await message.channel.send("Ce mail n'a pas été traité par l'agent seul : utilise « retiens » à la place.")
                return
            await asyncio.to_thread(self.actions.restore, it["mid"], it.get("folder"))  # sorti du dossier s'il y était rangé
            key = it.get("autokey") or f"auto:{it['sender']}"
            self.state.set(key, "")
            who = (f"le dossier {key.removeprefix('auto:dossier:')}" if key.startswith("auto:dossier:") else
                   f"les {learn.KIND_LABEL.get(key.removeprefix('auto:type:'), key.removeprefix('auto:type:'))}"
                   if key.startswith("auto:type:") else it["sender"])
            await message.channel.send(f"↩️ Annulé : le mail est revenu dans ta boîte, et l'autonomie pour "
                                       f"{who} est retirée. Je te le reposte.")
            post = await asyncio.to_thread(pipeline.process, self.gmail, self.actions, self.state, it["mid"], False, True)
            if post:
                post.pop("auto_action", None)
                await self.post_mail(post)
            return
        if m.group(1).startswith("bloqu"):
            self.state.add_rule("block", it["sender"])
            await message.channel.send(f"🚫 Les prochains mails de {it['sender']} iront à la corbeille.")
            return
        self.state.add_rule("keep", it["sender"])
        await message.channel.send(f"📌 {it['sender']} sera toujours retenu. Je traite ce mail maintenant.")
        if it.get("moved"):  # rangé ou mis à la corbeille par le filtre : on le remet d'abord dans la boîte
            await asyncio.to_thread(self.actions.restore, it["mid"],
                                    config.FILTERED_FOLDER if it["moved"] == "folder" else None)
        try:
            async with self.lock:
                post = await asyncio.to_thread(pipeline.process, self.gmail, self.actions, self.state, it["mid"], False, True)
        except Exception as e:
            await message.channel.send(f"⚠️ Impossible de traiter ce mail ({type(e).__name__}).")
            return
        if post:
            await self.post_mail(post)

    # ---------- apprentissage et autonomie ----------

    async def maybe_offer_autonomy(self, sender: str) -> None:
        action = learn.autonomy_candidate(self.state, sender)
        if not action or self.state.get(f"auto_offer_open:{sender.lower()}"):
            return
        ch = self.channel()
        k = int(self.state.get("offer_counter") or 0) + 1
        self.state.set("offer_counter", str(k))
        self.state.set(f"offer:{k}", json.dumps({"sender": sender.lower(), "action": action}))
        self.state.set(f"auto_offer_open:{sender.lower()}", "1")
        v = discord.ui.View(timeout=None)
        v.add_item(ActionButton("auto", k, label="Oui, fais-le seul", emoji="🤖", style=discord.ButtonStyle.success))
        v.add_item(ActionButton("autono", k, label="Non, continue à me demander", emoji="✋"))
        await self.service_send("learning", f"🤖 **Autonomie proposée** : tes {config.AUTONOMY_THRESHOLD} dernières "
                                f"décisions pour **{sender}** sont identiques → **{action}**.\nJe peux désormais le faire "
                                f"seul pour cet expéditeur. Jamais pour un mail sensible, suspect, ou qui attend une "
                                f"réponse. Tu verras chaque action au bilan du soir, avec « annule N ».",
                                view=v)

    async def maybe_offer_kind_autonomy(self, kind: str) -> None:
        action = learn.kind_candidate(self.state, kind)
        key = f"type:{kind}"
        if not action or self.state.get(f"auto_offer_open:{key}"):
            return
        k = int(self.state.get("offer_counter") or 0) + 1
        self.state.set("offer_counter", str(k))
        self.state.set(f"offer:{k}", json.dumps({"sender": key, "action": action}))
        self.state.set(f"auto_offer_open:{key}", "1")
        v = discord.ui.View(timeout=None)
        v.add_item(ActionButton("auto", k, label="Oui, pour tous ces mails", emoji="🤖", style=discord.ButtonStyle.success))
        v.add_item(ActionButton("autono", k, label="Non, continue à me demander", emoji="✋"))
        await self.service_send("learning", f"🤖 **Autonomie proposée par type** : tes {config.AUTONOMY_THRESHOLD} dernières "
                                f"décisions sur les **{learn.KIND_LABEL.get(kind, kind)}** sont identiques → **{action}**.\n"
                                f"Je peux le faire seul pour tous les mails de ce type, quel que soit l'expéditeur. "
                                f"Jamais pour un mail sensible, suspect, ou qui attend une réponse.", view=v)

    async def maybe_offer_folder_autonomy(self, folder: str) -> None:
        """Après 5 rangements d'affilée dans le dossier que je proposais : « je range seul dans ce dossier ? »"""
        key = f"dossier:{folder}"
        if not learn.folder_candidate(self.state, folder) or self.state.get(f"auto_offer_open:{key}"):
            return
        k = int(self.state.get("offer_counter") or 0) + 1
        self.state.set("offer_counter", str(k))
        self.state.set(f"offer:{k}", json.dumps({"sender": key, "action": f"Ranger dans {folder}"}))
        self.state.set(f"auto_offer_open:{key}", "1")
        v = discord.ui.View(timeout=None)
        v.add_item(ActionButton("auto", k, label=f"Oui, range seul dans {folder}"[:80], emoji="🤖",
                                style=discord.ButtonStyle.success))
        v.add_item(ActionButton("autono", k, label="Non, continue à me demander", emoji="✋"))
        await self.service_send("learning", f"🗂️ **Autonomie proposée pour le dossier {folder}** : les "
                                f"{learn.folder_streak(self.state, folder)} dernières fois que je t'ai proposé de ranger "
                                f"un mail dans **{folder}**, tu l'as fait.\nQuand je suis sûr qu'un mail va dans "
                                f"{folder}, je le range seul et je te le liste au bilan du soir (« annule N » pour défaire).\n"
                                f"Un mail sensible (facture, santé…) est seulement **rangé**, jamais supprimé. "
                                f"Les mails à traiter, suspects, à répondre, les invitations et rendez-vous restent "
                                f"toujours pour toi.", view=v)

    async def offer(self, kind: str, key: str, text: str) -> None:
        """Proposition d'autonomie pour une autre étape (brouillons en 1 clic, agenda)."""
        ch = self.channel()
        k = int(self.state.get("offer_counter") or 0) + 1
        self.state.set("offer_counter", str(k))
        self.state.set(f"offer:{k}", json.dumps({"kind": kind, "key": key}))
        self.state.set(f"offer_open:{key}", "1")
        v = discord.ui.View(timeout=None)
        v.add_item(ActionButton("auto", k, label="Oui", emoji="🤖", style=discord.ButtonStyle.success))
        v.add_item(ActionButton("autono", k, label="Non, pas encore", emoji="✋"))
        await self.service_send("learning", text, view=v)

    async def check_draft_readiness(self, sender: str) -> None:
        if learn.quick_send_candidate(self.state, sender):
            await self.offer("quick", f"quick:{sender.lower()}",
                             f"🎓 **Je me sens prêt pour {sender}** : mes {learn.draft_streak(self.state, sender)} "
                             f"derniers brouillons pour ce contact sont partis sans aucune retouche.\n"
                             f"Je te propose l'**envoi en 1 clic** : 📤 Envoyer part directement, sans l'étape de "
                             f"confirmation. C'est toujours toi qui cliques.")

    async def check_cal_readiness(self) -> None:
        if learn.cal_candidate(self.state):
            await self.offer("agenda", "agenda",
                             f"🎓 **Je me sens prêt pour l'agenda** : tu as ajouté les {learn.cal_streak(self.state)} "
                             f"derniers rendez-vous que j'ai détectés.\nJe te propose de les **ajouter seul** à ton "
                             f"agenda, sans inviter ni prévenir personne. Je te le signale à chaque fois dans le fil du mail.")

    async def handle_learning_button(self, interaction: discord.Interaction, action: str, k: int) -> None:
        msg = interaction.message
        if action in ("auto", "autono"):
            data = json.loads(self.state.get(f"offer:{k}") or "null")
            if not data or self.state.get(f"offer_done:{k}"):
                return
            self.state.set(f"offer_done:{k}", "1")
            if data.get("kind") in ("quick", "agenda"):
                key = data["key"]
                self.state.set(f"offer_open:{key}", "")
                if action == "auto":
                    self.state.set("auto_cal" if key == "agenda" else key, "1")
                    note = "✅ C'est noté. « retire autonomie " + ("agenda" if key == "agenda" else key.split(":", 1)[1]) \
                        + " » pour revenir en arrière."
                else:
                    cur = learn.cal_streak(self.state) if key == "agenda" else learn.draft_streak(self.state, key.split(":", 1)[1])
                    self.state.set(f"declined:{key}", str(cur))
                    note = "✋ D'accord, je te redemanderai plus tard."
                if msg:
                    await msg.edit(content=msg.content + "\n" + note, view=None)
                return
            self.state.set(f"auto_offer_open:{data['sender']}", "")
            if action == "auto":
                self.state.set(f"auto:{data['sender']}", data["action"])
                who = data["sender"].replace("dossier:", "dossier ", 1)
                note = f"✅ Autonomie accordée : {who} → {data['action']}. « retire autonomie {who} » pour annuler."
            else:
                if data["sender"].startswith("dossier:"):
                    total = learn.folder_total(self.state, data["sender"].removeprefix("dossier:"))
                else:
                    total = len([d for d in self.state.decisions_for(data["sender"], 1000) if not d["auto"]])
                self.state.set(f"auto_declined:{data['sender']}", str(total))
                note = "✋ D'accord, je continue à te demander."
            if msg:
                await msg.edit(content=msg.content + "\n" + note, view=None)
            return
        rule = self.state.set_style_rule(k, "active" if action == "rule" else "rejected")
        if msg and rule:
            await msg.edit(content=f"{'✅ Règle ajoutée' if action == 'rule' else '❌ Règle écartée'} : {rule['text']}", view=None)

    async def auto_handle(self, post: dict) -> None:
        """Action autonome accordée par Victor : appliquée sans poster, listée au bilan du soir (annulable)."""
        label = post["auto_action"]
        mid = post["gmail_id"]
        async with self.lock:
            if label == "Garder":
                note = await asyncio.to_thread(self.actions.keep_seen, mid)
            elif label == "Corbeille":
                note = await asyncio.to_thread(self.actions.trash, mid)
            elif label.startswith("Ranger dans "):
                try:
                    note = await asyncio.to_thread(self.actions.move, mid, label.removeprefix("Ranger dans "))
                except Exception:
                    note = None  # dossier renommé ou supprimé : la carte arrive comme d'habitude
            else:
                note = None
        if note is None:
            await self.post_mail({**post, "auto_action": None})
            return
        self.state.record_decision(0, post["sender"], post.get("advice") or "", label, post.get("state") or "",
                                   bool(post.get("sensitive")), auto=True, kind=post.get("kind") or "")
        if label != "Corbeille" and post.get("kind") in learn.PERISH_DAYS:
            learn.schedule_perish(self.state, mid, post["sender"], post["subject"], post["kind"])
        self.state.log_filtered(pipeline._today(), {"mid": mid, "sender": post["sender"], "subject": post["subject"][:120],
                                                    "reason": f"🤖 traité seul : {note}", "auto": True,
                                                    "autokey": post.get("auto_key") or f"auto:{post['sender'].lower()}",
                                                    "folder": label.removeprefix("Ranger dans ") if label.startswith("Ranger dans ") else None})
        log.info("Autonome  %s  %s → %s", mid, post["sender"], label)

    async def propose_style_rules(self) -> None:
        last = int(self.state.get("style_last") or 0)
        pairs = self.state.draft_pairs(limit=15, since=last)
        pairs = [p for p in pairs if learn.similarity(p["proposed"], p["sent"]) < 0.97 or json.loads(p["instructions"] or "[]")]
        if len(pairs) < 3:
            return
        self.state.set("style_last", str(int(time.time())))
        rules = await asyncio.to_thread(llm.propose_style, pairs, [r["text"] for r in self.state.style_rules()])
        if not rules:
            return
        await self.service_send("learning", f"📝 **{len(rules)} règle(s) de style tirée(s) de tes corrections de la "
                                f"semaine.** Valide celles qui te ressemblent : elles guideront tous les prochains brouillons.")
        for text in rules:
            rid = self.state.add_style_rule(text)
            v = discord.ui.View(timeout=None)
            v.add_item(ActionButton("rule", rid, label="Valider", emoji="✅", style=discord.ButtonStyle.success))
            v.add_item(ActionButton("ruleno", rid, label="Écarter", emoji="❌"))
            await self.service_send("learning", f"• {text}", view=v)

    # ---------- automatisations : périssables, désinscription, briefing, relances, ménage ----------

    async def process_perish(self) -> None:
        """Codes et suivis de livraison : à la corbeille après 1 ou 3 jours, s'ils sont encore en boîte ou écartés."""
        due = learn.due_perish(self.state)
        if not due:
            return
        folder_id = self.actions.label_id(config.FILTERED_FOLDER) if config.FILTERED_ACTION == "dossier" else None
        for it in due:
            try:
                msg = await asyncio.to_thread(self.gmail.get_message, it["mid"])
            except Exception:
                continue
            labels = set(msg.get("labelIds", []))
            if "TRASH" in labels or not ("INBOX" in labels or (folder_id and folder_id in labels)):
                continue  # déjà supprimé, ou rangé par toi ailleurs : on n'y touche pas
            async with self.lock:
                await asyncio.to_thread(self.actions.trash, it["mid"])
            self.state.log_filtered(pipeline._today(), {
                "mid": it["mid"], "sender": it["sender"], "subject": it["subject"],
                "reason": f"🗑️ périmé ({'code' if it['kind'] == 'code' else 'livraison'}), mis à la corbeille",
                "auto": True})
            n = self.state.get(f"perishn:{it['mid']}")
            post = self.state.post_by_number(int(n)) if n else None
            if post and post["status"] != "done":
                self.state.update_post(post["n"], status="done", note="périmé, mis à la corbeille")
                self.state.set(f"done_at:{post['n']}", str(int(time.time())))
                await self.refresh(post["n"])
                await self.close_thread(post)
            log.info("Périmé    %s  %s → corbeille", it["mid"], it["sender"])

    async def propose_unsubscribes(self) -> None:
        for sender, data in learn.unsubscribe_candidates(self.state, config.UNSUB_THRESHOLD):
            data["offered"] = True
            self.state.set(f"unsub:{sender}", json.dumps(data))
            k = int(self.state.get("unsub_counter") or 0) + 1
            self.state.set("unsub_counter", str(k))
            self.state.set(f"unsuboffer:{k}", sender)
            v = discord.ui.View(timeout=None)
            v.add_item(ActionButton("unsub", k, label="Se désabonner", emoji="🚫", style=discord.ButtonStyle.danger))
            v.add_item(ActionButton("unsubno", k, label="Non, je garde", emoji="✋"))
            await self.service_send("learning", f"🚫 **Se désabonner de {sender} ?** Tu as jeté ou je t'ai écarté "
                                    f"{data['count']} de ses mails. Le désabonnement passe par son lien officiel en un "
                                    f"clic, et ses prochains mails iront à la corbeille au cas où.", view=v)

    async def handle_unsub(self, interaction, k: int, accept: bool) -> None:
        sender = self.state.get(f"unsuboffer:{k}")
        msg = interaction.message if interaction is not None else None
        if not sender or self.state.get(f"unsubdone:{k}"):
            return
        self.state.set(f"unsubdone:{k}", "1")
        data = json.loads(self.state.get(f"unsub:{sender}") or "{}")
        if not accept:
            note = "✋ D'accord, je ne te le reproposerai pas."
        else:
            try:
                status = await asyncio.to_thread(unsubscribe_one_click, data["url"])
                data["done"] = True
                self.state.set(f"unsub:{sender}", json.dumps(data))
                self.state.add_rule("block", sender)
                note = (f"✅ Désabonnement demandé (réponse {status}). Ses éventuels derniers mails iront à la corbeille "
                        f"(« débloque {sender} » pour annuler).")
            except Exception as e:
                self.state.set(f"unsubdone:{k}", "")
                note = f"⚠️ Désabonnement impossible ({type(e).__name__}). Tu peux le bloquer à la place (🚫 sous un de ses mails)."
        if msg:
            await msg.edit(content=msg.content + "\n" + note, view=None)

    async def send_briefing(self) -> None:
        """Briefing du matin : agenda du jour, mails en attente, relances prêtes, engagements. Un seul message."""
        ch = self.channel()
        lines = [f"☀️ **Ta journée du {datetime.now(ZoneInfo(config.TIMEZONE)):%d/%m}**"]
        try:
            events = await asyncio.to_thread(agenda_today, self.gmail)
        except Exception:
            events = None
        if events:
            lines.append("\n🗓️ **Agenda**")
            for e in events[:10]:
                when = "journée" if e["all_day"] else e["start"][11:16]
                lines.append(f"• {when} · {e['title']}" + (f" ({e['location']})" if e.get("location") else ""))
        elif events == []:
            lines.append("\n🗓️ Rien à l'agenda aujourd'hui.")
        for p in self.state.open_posts():
            await self.refresh(p["n"])
        pending = [p for p in self.state.open_posts() if p["status"] != "replied" and not self.state.get(f"relance:{p['n']}")]
        if pending and ch is not None:
            lines.append(f"\n📬 **{len(pending)} mail(s) attendent ton action**")
            for p in pending[:15]:
                url = f"https://discord.com/channels/{ch.guild.id}/{ch.id}/{p['discord_id']}"
                age = int((time.time() - p["created_at"]) / 86400)
                late = f" ⏰ {age} j" if age >= config.FOLLOWUP_DAYS else ""
                lines.append(f"• [{self.thread_name(p)}](<{url}>) → {p['advice']}{late}")
        # Relances et engagements
        try:
            cands = await asyncio.to_thread(unanswered_sent, self.gmail, config.FOLLOWUP_DAYS)
            cands = [c for c in cands if int(self.state.get(f"fu:{c['thread_id']}") or 0) < 3]
            checked = await asyncio.to_thread(llm.followup_check, cands)
        except llm.BudgetExceeded:
            checked = []
        except Exception:
            log.exception("Relances du matin")
            checked = []
        relances, promises = [], [c for c in checked if c["commitment"]]
        for c in [c for c in checked if c["expects_reply"]][:3]:
            if self.state.get(f"relanced:{c['thread_id']}"):
                continue
            try:
                post = await asyncio.to_thread(pipeline.make_relance, self.gmail, self.actions, self.state, c)
            except llm.BudgetExceeded:
                break
            except Exception:
                log.exception("Relance %s", c["thread_id"])
                continue
            if post:
                self.state.set(f"relanced:{c['thread_id']}", "1")
                await self.post_mail(post)
                relances.append(c)
        for c in {x["thread_id"]: x for x in checked}.values():
            self.state.set(f"fu:{c['thread_id']}", str(int(self.state.get(f"fu:{c['thread_id']}") or 0) + 1))
        if relances:
            lines.append(f"\n↩️ **{len(relances)} relance(s) prête(s)** dans le salon (📤 pour envoyer) :")
            for c in relances:
                lines.append(f"• {c['to'][:60]} : {c['subject'][:70]} (envoyé il y a {c['days']} j)")
        if promises:
            lines.append("\n🤝 **Tes engagements**")
            for c in promises:
                lines.append(f"• À {c['to'][:60]} : « {c['commitment']} » (il y a {c['days']} j)")
        plan = self.advice_plan()
        v = None
        if plan:
            v = discord.ui.View(timeout=None)
            v.add_item(ActionButton("okall", 0, label=f"Valider les {len(plan)} propositions", emoji="✅",
                                    style=discord.ButtonStyle.success))
            lines.append(f"\n✅ Le bouton ci-dessous applique d'un coup les {len(plan)} proposition(s) des cartes "
                         f"(je te montre la liste avant).")
        await self.service_send("briefing", "\n".join(lines), view=v, ping=True)

    # ---------- tableau de bord (toujours en bas du salon) ----------

    def dashboard_state(self) -> tuple[discord.Embed, discord.ui.View | None, str]:
        ch = self.channel()
        entries = [(card_group(d), d) for d in (self.post_data(p) for p in self.state.open_posts()) if d["status"] != "done"]
        lots = 0
        for k in json.loads(self.state.get("lot_ids") or "[]"):
            lot = self.lot(k)
            if lot and not lot.get("done") and lot_open_items(lot):
                lots += 1
        plan = len(self.advice_plan())
        base = f"https://discord.com/channels/{ch.guild.id}/{ch.id}" if ch is not None else ""
        now = datetime.now(ZoneInfo(config.TIMEZONE))
        embed = dashboard_embed(entries, lots, len(self.waiting_offers()), plan, base, now)
        # Empreinte sans l'heure : on ne réécrit le message que si quelque chose a changé.
        key = json.dumps([embed.description, embed.color.value if embed.color else 0, plan])
        return embed, dashboard_view(plan), key

    async def update_dashboard(self, force: bool = False) -> None:
        """Un seul tableau de bord, toujours le dernier message du salon : modifié sur place, ou republié en bas quand
        un message arrive dessous. Jamais de mention, donc jamais de notification."""
        ch = self.channel()
        if ch is None:
            return
        embed, view, key = self.dashboard_state()
        last = getattr(ch, "last_message_id", None)
        at_bottom = last is None or str(last) == self.state.get("dash_id")
        if not force and key == self.state.get("dash_key") and at_bottom:
            return
        mid = self.state.get("dash_id")
        if mid and at_bottom:
            try:  # le tableau est encore le dernier message du salon : mis à jour sur place
                msg = await ch.fetch_message(int(mid))
                await msg.edit(content=None, embed=embed, view=view)
                self.state.set("dash_key", key)
                return
            except discord.NotFound:
                pass  # supprimé à la main : on le republie
        # Un message est arrivé dessous : on republie le tableau tout en bas (sans mention, donc sans notification).
        if mid:
            try:
                await ch.get_partial_message(int(mid)).delete()
            except discord.HTTPException:
                pass
        msg = await ch.send(embed=embed, view=view or discord.utils.MISSING, allowed_mentions=discord.AllowedMentions.none())
        self.state.set("dash_id", str(msg.id))
        self.state.set("dash_key", key)

    async def dashboard_loop(self) -> None:
        await self.wait_until_ready()
        first = True
        while not self.is_closed():
            try:
                await self.update_dashboard(force=first)
                first = False
            except Exception:
                log.exception("Tableau de bord")
            await asyncio.sleep(DASH_REFRESH)

    # ---------- grand ménage : mails gardés depuis longtemps ----------

    def sweep(self, k: int) -> dict | None:
        raw = self.state.get(f"sweep:{k}")
        return json.loads(raw) if raw else None

    def save_sweep(self, k: int, data: dict) -> None:
        self.state.set(f"sweep:{k}", json.dumps(data, ensure_ascii=False))

    async def send_sweep(self, manual: bool = False) -> None:
        """Grand ménage : les mails restés plus de SWEEP_DAYS jours dans ta boîte, sur une carte à 3 choix.
        Un mail « gardé encore » ne revient pas avant SWEEP_DAYS jours."""
        open_ids = {p["gmail_id"] for p in self.state.open_posts()}
        now = time.time()
        items = [x for x in await asyncio.to_thread(inbox_older, self.gmail, config.SWEEP_DAYS, 50)
                 if x["mid"] not in open_ids and float(self.state.get(f"sweepkeep:{x['mid']}") or 0) < now]
        if not items:
            if manual:
                await self.service_send("sweep", f"🧹 Rien à ranger : aucun mail de plus de {config.SWEEP_DAYS} jours "
                                                 f"dans ta boîte (hors ceux que tu as gardés exprès).")
            return
        k = int(self.state.get("sweep_counter") or 0) + 1
        self.state.set("sweep_counter", str(k))
        data = {"items": [{**x, "st": "open"} for x in items[:SWEEP_MAX]], "more": max(0, len(items) - SWEEP_MAX)}
        msg = await self.service_send("sweep", sweep_render(k, data), view=sweep_view(k, data))
        if msg is not None:
            data["discord_id"] = str(msg.id)
        self.save_sweep(k, data)

    async def refresh_sweep(self, k: int, data: dict, message=None) -> None:
        self.save_sweep(k, data)
        try:
            msg = message or await self.channel().fetch_message(int(data["discord_id"]))
            if sweep_view(k, data) is None:
                await msg.edit(content=sweep_render(k, data), embed=None, view=None)
            else:
                await msg.edit(content=None, embed=text_embed(sweep_render(k, data), CARD_COLORS["sweep"]),
                               view=sweep_view(k, data))
        except (discord.HTTPException, KeyError, ValueError, AttributeError):
            log.warning("Carte du grand ménage #%d non mise à jour", k)
        if not [x for x in data["items"] if x["st"] == "open"] and data.get("discord_id"):
            self.mark_answered(types_ns(id=data["discord_id"]))  # plus rien en attente : nettoyée comme le reste

    async def do_sweep(self, k: int, action: str, numbers: set[int] | None = None, message=None) -> str:
        """action : trash (corbeille, récupérable 30 jours) ou archive. Seulement les mails encore dans ta boîte."""
        data = self.sweep(k)
        if not data:
            return "Ce grand ménage est périmé : écris « ménage » pour en lancer un nouveau."
        done = skipped = 0
        for i, x in enumerate(data["items"], 1):
            if x["st"] != "open" or (numbers is not None and i not in numbers):
                continue
            try:
                msg = await asyncio.to_thread(self.gmail.get_message, x["mid"])
                if "INBOX" not in msg.get("labelIds", []):
                    x["st"] = "gone"  # déjà rangé ou supprimé ailleurs : on n'y touche pas
                    skipped += 1
                    continue
                async with self.lock:
                    if action == "trash":
                        await asyncio.to_thread(self.actions.trash, x["mid"])
                    else:
                        await asyncio.to_thread(archive, self.gmail, x["mid"])
                x["st"] = action
                done += 1
            except Exception:
                log.warning("Grand ménage : %s impossible sur %s", action, x["mid"])
        await self.refresh_sweep(k, data, message)
        what = "mis à la corbeille (récupérables 30 jours)" if action == "trash" else "archivé(s) (dans « Tous les messages »)"
        return f"🧹 {done} mail(s) {what}." + (f" {skipped} déjà rangé(s) ailleurs, pas touché(s)." if skipped else "")

    async def sweep_keep(self, k: int, idxs: list[int], message=None) -> str:
        data = self.sweep(k)
        if not data:
            return "Ce grand ménage est périmé."
        until = time.time() + config.SWEEP_DAYS * 86400
        kept = 0
        for i in idxs:
            if 0 <= i < len(data["items"]) and data["items"][i]["st"] == "open":
                data["items"][i]["st"] = "kept"
                self.state.set(f"sweepkeep:{data['items'][i]['mid']}", str(until))
                kept += 1
        await self.refresh_sweep(k, data, message)
        return f"📌 {kept} mail(s) gardé(s) : je ne t'en reparle pas avant {config.SWEEP_DAYS} jours."

    async def on_sweep_keep(self, interaction: discord.Interaction, k: int, idxs: list[int]) -> None:
        if interaction.user.id != config.OWNER_USER_ID:
            await interaction.response.send_message("Réservé au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer()
        text = await self.sweep_keep(k, idxs, interaction.message)
        if getattr(interaction, "followup", None) is not None:
            await interaction.followup.send(text, ephemeral=True)

    async def on_reminders_command(self, message: discord.Message) -> None:
        text = message.content.strip().lower()
        m = re.fullmatch(r"archive\s+tout(?:\s+sauf\s+([\d,\s]+))?", text)
        m2 = re.fullmatch(r"archive\s+([\d,\s]+)", text)
        k = int(self.state.get("sweep_counter") or 0)
        data = self.sweep(k) if k else None
        if not (m or m2) or not data:
            await message.channel.send("Écris « archive tout », « archive tout sauf 2, 5 » ou « archive 1, 3 » "
                                       "(numéros du dernier grand ménage), ou « ménage » pour en lancer un.")
            return
        if m:
            excl = {int(x) for x in re.findall(r"\d+", m.group(1) or "")}
            numbers = {i for i in range(1, len(data["items"]) + 1) if i not in excl}
        else:
            numbers = {int(x) for x in re.findall(r"\d+", m2.group(1))}
        await message.channel.send(await self.do_sweep(k, "archive", numbers))

    async def cleanup(self) -> None:
        """Supprime du salon les mails traités depuis plus de CLEANUP_HOURS (message + fil). Le mail reste dans Gmail."""
        if config.CLEANUP_HOURS <= 0:
            return
        ch = self.channel()
        if ch is None:
            return
        for p in self.state.done_posts():
            n = p["n"]
            if self.state.get(f"cleaned:{n}"):
                continue
            done_at = self.state.get(f"done_at:{n}")
            if done_at is None:  # traité avant cette version : on démarre le délai maintenant
                self.state.set(f"done_at:{n}", str(int(time.time())))
                continue
            if time.time() - int(done_at) < config.CLEANUP_HOURS * 3600:
                continue
            try:
                th = self.get_channel(int(p["discord_id"])) or await self.fetch_channel(int(p["discord_id"]))
                if isinstance(th, discord.Thread):
                    await th.delete()
            except discord.HTTPException:
                pass  # pas de fil, ou pas le droit de le supprimer : il reste archivé
            try:
                await ch.get_partial_message(int(p["discord_id"])).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.warning("Message du mail #%d non supprimé", n)
                continue
            self.state.set(f"cleaned:{n}", "1")
            log.info("Nettoyage : mail #%d retiré du salon", n)
        await self.cleanup_service_messages(ch)
        try:
            await self.sweep_channel(ch)
        except Exception:
            log.exception("Nettoyage des anciens messages du salon")
        for k in json.loads(self.state.get("lot_ids") or "[]"):
            lot = self.lot(k)
            if (not lot or not lot.get("done") or lot.get("cleaned")
                    or time.time() - lot.get("done_at", 0) < config.CLEANUP_HOURS * 3600):
                continue
            try:
                await ch.get_partial_message(int(lot["discord_id"])).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.warning("Carte du lot #%d non supprimée", k)
                continue
            lot["cleaned"] = True
            self.save_lot(k, lot)
            log.info("Nettoyage : lot #%d retiré du salon", k)

    async def cleanup_service_messages(self, ch) -> None:
        """Retire du salon les messages de service lus (briefing, bilan, comptes rendus) après CLEANUP_HOURS.
        Une proposition reste tant que tu n'as pas cliqué sur un de ses boutons."""
        sent = json.loads(self.state.get("svc_msgs") or "[]")
        # Le dernier briefing et le dernier bilan restent jusqu'à l'arrivée du suivant (à lire le lendemain matin).
        latest = {}
        for m in sent:
            if m.get("key") in ("briefing", "report"):
                latest[m["key"]] = max(latest.get(m["key"], 0), m["at"])
        keep = []
        for m in sent:
            old = time.time() - m["at"] >= config.CLEANUP_HOURS * 3600
            waiting = m.get("view") and not m.get("answered") and m.get("key") not in ("briefing", "report")
            current = m.get("key") in latest and m["at"] >= latest[m["key"]] - 120  # toutes les parties du dernier
            if not old or waiting or current:
                keep.append(m)
                continue
            try:
                await ch.get_partial_message(int(m["id"])).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                keep.append(m)
        self.state.set("svc_msgs", json.dumps(keep))

    async def send_followups(self) -> None:
        """Relances du jour : tes envois sans réponse et tes engagements. Rien n'est posté si tout est à jour."""
        ch = self.channel()
        if ch is None:
            return
        cands = await asyncio.to_thread(unanswered_sent, self.gmail, config.FOLLOWUP_DAYS)
        cands = [c for c in cands if int(self.state.get(f"fu:{c['thread_id']}") or 0) < 3]  # 3 rappels max
        try:
            checked = await asyncio.to_thread(llm.followup_check, cands)
        except llm.BudgetExceeded:
            return
        waiting = [c for c in checked if c["expects_reply"]]
        promises = [c for c in checked if c["commitment"]]
        if not waiting and not promises:
            return
        lines = ["☀️ **Relances du jour**"]
        if waiting:
            lines.append("\n📭 **Sans réponse à tes mails :**")
            for c in waiting:
                lines.append(f"• À {c['to'][:60]} : {c['subject'][:70]} (envoyé il y a {c['days']} j)")
        if promises:
            lines.append("\n🤝 **Tes engagements :**")
            for c in promises:
                lines.append(f"• À {c['to'][:60]} : « {c['commitment']} » (il y a {c['days']} j)")
        for c in {x["thread_id"]: x for x in waiting + promises}.values():
            self.state.set(f"fu:{c['thread_id']}", str(int(self.state.get(f"fu:{c['thread_id']}") or 0) + 1))
        await self.service_send("reminders", "\n".join(lines), view=outlook_view())

    async def check_replies(self) -> None:
        """Repère les mails auxquels Victor a répondu (depuis Outlook ou ailleurs). Aucun appel au modèle."""
        for p in self.state.open_posts():
            if p["status"] not in ("pending", "awaiting_folder"):
                continue
            tid = p.get("thread_id")
            if not tid:
                tid = await asyncio.to_thread(self.actions.thread_of, p["gmail_id"])
                if not tid:
                    continue
                self.state.update_post(p["n"], thread_id=tid)
            rid = await asyncio.to_thread(self.actions.replied_since, tid, p["created_at"] * 1000)
            if rid:
                self.state.update_post(p["n"], status="replied")
                if rid != "?":
                    try:
                        sent = await asyncio.to_thread(self.gmail.get_message, rid)
                        self.state.log_draft(p["n"], p["sender"], p["subject"],
                                             sent=strip_signature(clean_body(sent, max_chars=3000)))
                        await self.check_draft_readiness(p["sender"])
                    except Exception:
                        log.warning("Réponse #%d non mémorisée", p["n"])
                await self.refresh(p["n"])  # la carte affiche « 📤 Répondu »
                await self.note(p, "📤 Réponse envoyée détectée. Range ou garde le mail avec les boutons de la carte.")
                log.info("Mail #%d : réponse envoyée détectée", p["n"])

    async def close_thread(self, post: dict, lock: bool = True) -> None:
        """Archive (et verrouille si lock) le fil du mail : il quitte la liste des fils actifs mais reste consultable."""
        try:
            th = self.get_channel(int(post["discord_id"])) or await self.fetch_channel(int(post["discord_id"]))
        except (discord.NotFound, discord.Forbidden):
            return  # pas de fil pour ce mail
        except discord.HTTPException:
            return
        if not isinstance(th, discord.Thread) or th.archived:
            return
        try:
            await th.edit(archived=True, locked=lock)
        except discord.Forbidden:
            try:
                await th.edit(archived=True)
            except discord.HTTPException:
                pass
        except discord.HTTPException:
            pass

    # ---------- rappel des mails en attente ----------

    async def reminder_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            now = datetime.now(ZoneInfo(config.TIMEZONE))
            day = now.strftime("%Y-%m-%d")
            if now.hour == config.FOLLOWUP_HOUR and self.state.get("last_followup") != day:
                self.state.set("last_followup", day)
                try:
                    await self.send_briefing()
                except Exception:
                    log.exception("Briefing du matin")
                if now.weekday() == 6:
                    try:
                        await self.send_sweep()
                    except Exception:
                        log.exception("Grand ménage")
            if now.strftime("%H:%M") >= config.REPORT_TIME and self.state.get("last_report") != day:
                self.state.set("last_report", day)
                try:
                    await self.evening_report()
                except Exception:
                    log.exception("Bilan du soir")
            if time.time() - float(self.state.get("last_cleanup") or 0) > 600:  # nettoyage toutes les 10 minutes
                self.state.set("last_cleanup", str(time.time()))
                try:
                    await self.cleanup()
                except Exception:
                    log.exception("Nettoyage du salon")
                try:
                    await self.process_perish()
                except Exception:
                    log.exception("Mails périssables")
            await asyncio.sleep(60)

    # ---------- actions ----------

    async def apply(self, post: dict, action: str, folder: str | None = None, close: bool = True) -> str:
        """Exécute une action Gmail et met à jour le message Discord. Renvoie le compte rendu."""
        mid = post["gmail_id"]
        async with self.lock:
            if action == "keep":
                note = await asyncio.to_thread(self.actions.keep_seen, mid)
            elif action == "trash":
                note = await asyncio.to_thread(self.actions.trash, mid)
            elif action == "move":
                note = await asyncio.to_thread(self.actions.move, mid, folder)
            else:
                raise ValueError(action)
        self.state.update_post(post["n"], status="done", note=note)
        self.state.set(f"done_at:{post['n']}", str(int(time.time())))
        if self.state.get(f"event:{post['n']}") and not self.state.get("auto_cal"):
            learn.record_cal_outcome(self.state, bool(self.state.get(f"cal:{post['n']}")))
            try:
                await self.check_cal_readiness()
            except Exception:
                log.exception("Proposition agenda")
        label = learn.action_label(action, folder, replied=post.get("status") == "replied")
        kind = self.state.get(f"kind:{post['n']}") or ""
        self.state.record_decision(post["n"], post["sender"], post.get("advice") or "", label,
                                   post.get("state") or "", bool(post.get("sensitive")), kind=kind)
        if action == "trash":
            learn.count_unwanted(self.state, post["sender"], json.loads(self.state.get(f"unsubinfo:{post['n']}") or "null"))
        try:
            await self.maybe_offer_autonomy(post["sender"])
            if kind:
                await self.maybe_offer_kind_autonomy(kind)
            if label.startswith("Ranger dans "):
                await self.maybe_offer_folder_autonomy(label.removeprefix("Ranger dans "))
        except Exception:
            log.exception("Proposition d'autonomie")
        self.state.set(f"awaiting_folder:{post['n']}", "0")
        await self.refresh(post["n"], note)
        if close:
            await self.close_thread(post)
        log.info("Action #%d : %s", post["n"], note)
        return note

    def advice_plan(self, excluded: set[int] = frozenset(), only: set[int] | None = None) -> list[dict]:
        """Mails en attente dont la proposition peut s'appliquer d'un coup (même règle que « ok tout »)."""
        out = []
        for p in self.state.open_posts():
            if p["n"] in excluded or (only is not None and p["n"] not in only):
                continue
            if p["status"] not in ("pending", "replied"):
                continue
            a = p.get("advice") or ""
            if a in ("Corbeille", "Garder", "Répondre") or a.startswith("Ranger dans "):
                out.append(p)
        return out

    async def apply_all(self, excluded: set[int] = frozenset(), only: set[int] | None = None) -> str:
        done, skipped = [], []
        planned = {p["n"] for p in self.advice_plan(excluded, only)}
        for p in self.state.open_posts():
            if p["n"] in excluded or (only is not None and p["n"] not in only):
                continue
            if p["status"] not in ("pending", "replied"):
                continue
            if p["n"] not in planned:
                skipped.append(f"#{p['n']}")
                continue
            try:
                note = await self.apply_advice(p)
                (done if note else skipped).append(f"#{p['n']}" + (f" → {note}" if note else ""))
            except Exception as e:
                skipped.append(f"#{p['n']} (erreur {type(e).__name__})")
        lines = [f"✅ Appliqué : {', '.join(done)}" if done else "Rien à appliquer."]
        if skipped:
            lines.append(f"Sans proposition, à traiter à la main : {', '.join(skipped)}")
        return "\n".join(lines)

    async def apply_advice(self, post: dict) -> str | None:
        a = post.get("advice") or ""
        if a == "Corbeille":
            return await self.apply(post, "trash")
        if a in ("Garder", "Répondre"):
            return await self.apply(post, "keep")
        if a.startswith("Ranger dans "):
            return await self.apply(post, "move", a.removeprefix("Ranger dans "))
        return None

    async def refresh(self, n: int, note: str | None = None) -> None:
        """Réécrit le message Discord d'un mail (après une action ou un nouveau brouillon)."""
        post = self.state.post_by_number(n)
        ch = self.channel()
        if not post or ch is None:
            return
        data = self.post_data(post)
        data["note"] = note or post.get("note")
        done = post["status"] == "done"
        view = None if done else actions_view(n, data)
        head_id = self.state.get(f"thead:{n}")  # boutons en tête de fil : seulement les mails d'avant la carte unique
        chan_view = None if done else card_view(n, data, await self.folder_list())
        try:
            msg = await ch.fetch_message(int(post["discord_id"]))
        except discord.NotFound:
            # Message supprimé à la main dans le salon : on clôt ce mail côté agent, sans toucher à Gmail.
            if post["status"] != "done":
                self.state.update_post(n, status="done", note="retiré du salon")
                self.state.set(f"cleaned:{n}", "1")
                log.info("Mail #%d : message supprimé du salon, clos sans action Gmail", n)
            return
        except discord.HTTPException:
            log.warning("Impossible de lire le message #%d", n)
            return
        try:
            # garde la mention si la carte en avait une (pas de nouvelle notification)
            ping = not done and (msg.content or "").startswith(f"<@{config.OWNER_USER_ID}>")
            await msg.edit(content=card_content(n, data, ping), embed=card_embed(n, data), view=chan_view)
        except discord.HTTPException:
            log.warning("Impossible de mettre à jour le message #%d", n)
        if head_id:
            try:
                th = self.get_channel(int(post["discord_id"])) or await self.fetch_channel(int(post["discord_id"]))
                if isinstance(th, discord.Thread):
                    if th.archived and post["status"] != "done":
                        await th.edit(archived=False)
                    head = th.get_partial_message(int(head_id))
                    if post["status"] == "done":
                        await head.edit(content=f"✅ **Traité** : {data['note'] or ''}", view=None)
                    else:
                        await head.edit(view=view)
            except discord.HTTPException:
                log.warning("Impossible de mettre à jour le fil #%d", n)

    async def thread_reply(self, post: dict, text: str, view: discord.ui.View | None = None, ping: bool = True) -> None:
        """Répond dans le fil du message d'un mail (créé si besoin, avec une mention pour te notifier)."""
        ch = self.channel()
        msg = await ch.fetch_message(int(post["discord_id"]))
        thread = msg.thread
        if thread is None:
            thread = await msg.create_thread(name=self.thread_name(post), auto_archive_duration=10080)
        # Une seule mention par fil (elle t'y abonne) : la première fois que l'agent a besoin de toi.
        first = ping and self.state.get(f"pinged:{post['n']}") is None
        if first:
            self.state.set(f"pinged:{post['n']}", "1")
        prefix = f"<@{config.OWNER_USER_ID}> " if first else ""
        parts = chunks(prefix + text)
        for i, part in enumerate(parts):
            kw = {"view": view} if view and i == len(parts) - 1 else {}
            await thread.send(part, allowed_mentions=self.mention() if first and i == 0 else discord.AllowedMentions.none(), **kw)

    # ---------- réactions ----------

    REACTIONS = {"👍": "advice", "✅": "keep", "🗑": "trash", "✏": "draft", "📨": "folder"}

    async def on_raw_reaction_add(self, ev: discord.RawReactionActionEvent) -> None:
        """Les réactions restent possibles, en plus des boutons."""
        if ev.user_id != config.OWNER_USER_ID or ev.channel_id != config.DISCORD_CHANNEL_ID:
            return
        post = self.state.post_by_discord(ev.message_id)
        if post is None or post["status"] == "done":
            return
        action = self.REACTIONS.get(norm_emoji(str(ev.emoji)))
        if action:
            await self.dispatch_action(post, action)

    def claim(self, interaction: discord.Interaction) -> bool:
        """discord.py transmet le même clic deux fois (élément dynamique + vue mémorisée) : on n'en traite qu'un."""
        now = time.time()
        self.handled = {k: t for k, t in self.handled.items() if now - t < 900}
        key = getattr(interaction, "id", None)
        if key is None:
            return True
        if key in self.handled:
            return False
        self.handled[key] = now
        return True

    async def on_button(self, interaction: discord.Interaction, action: str, n: int, i: int | None,
                        claimed: bool = False) -> None:
        if not claimed and not self.claim(interaction):
            return
        log.info("Clic %s sur #%s", action, n)
        if action == "menu":
            return  # le menu est géré par MenuSelect
        if interaction.user.id != config.OWNER_USER_ID:
            await interaction.response.send_message("Réservé au propriétaire.", ephemeral=True)
            return
        if action == "outlook":
            await interaction.response.send_message("📬", view=outlook_view() or discord.utils.MISSING, ephemeral=True)
            return
        if action in ("unsub", "unsubno", "auto", "autono", "rule", "ruleno", "inv", "invno"):
            self.mark_answered(interaction.message)  # la proposition n'est plus « en attente » au bilan du soir
        if action == "okall":
            # Étape 1 : la liste de ce qui sera fait, visible de toi seul. Rien n'est appliqué avant ta confirmation.
            plan = self.advice_plan()
            if not plan:
                await interaction.response.send_message("Rien à valider : aucun mail en attente avec une proposition.",
                                                        ephemeral=True)
                return
            v = discord.ui.View(timeout=None)
            v.add_item(ActionButton("okallgo", 0, label=f"Oui, appliquer les {len(plan)}", emoji="✅",
                                    style=discord.ButtonStyle.success))
            lines = [f"Je vais appliquer {len(plan)} proposition(s) :"] + [f"• #{p['n']} {self.thread_name(p)} → {p['advice']}"
                                                                         for p in plan[:20]]
            if len(plan) > 20:
                lines.append(f"… et {len(plan) - 20} autre(s).")
            lines.append("Les mails qui attendent une réponse sont seulement gardés. Tout reste récupérable dans Gmail.")
            await interaction.response.send_message("\n".join(lines)[:1990], view=v, ephemeral=True)
            return
        if action == "okallgo":
            await interaction.response.defer()
            text = await self.apply_all()
            await interaction.followup.send(text[:1990], ephemeral=True)
            return
        if action == "edit":
            post = self.state.post_by_number(n)
            if post is None or post["status"] == "done" or not post.get("draft_id"):
                await interaction.response.send_message("Pas de brouillon modifiable pour ce mail.", ephemeral=True)
                return
            text = self.state.get(f"drafttext:{n}")
            if text is None:
                d = await asyncio.to_thread(self.actions.draft_details, post["draft_id"])
                text = strip_signature(d["text"])
            await interaction.response.send_modal(EditModal(self, n, text))
            return
        if action == "instr":
            post = self.state.post_by_number(n)
            if post is None or post["status"] in ("done", "replied"):
                await interaction.response.send_message(f"#{n} est déjà traité.", ephemeral=True)
                return
            await interaction.response.send_modal(InstructionModal(self, n))
            return
        if action in ("unsub", "unsubno"):
            await interaction.response.defer()
            await self.handle_unsub(interaction, n, action == "unsub")
            return
        if action in ("sweep", "sweepdel", "sweepno"):
            await interaction.response.defer()
            if action == "sweepno":  # ancienne version du grand ménage
                if interaction.message is not None:
                    await interaction.message.edit(view=None)
                return
            text = await self.do_sweep(n, "trash" if action == "sweepdel" else "archive", message=interaction.message)
            if getattr(interaction, "followup", None) is not None:
                await interaction.followup.send(text, ephemeral=True)
            return
        if action in ("auto", "autono", "rule", "ruleno"):
            await interaction.response.defer()
            await self.handle_learning_button(interaction, action, n)
            return
        if action in ("inv", "invno"):
            await interaction.response.defer()
            await self.handle_invite(interaction, n, action == "inv")
            return
        if action in ("lotdel", "lotkeep"):
            await interaction.response.defer()
            await self.handle_lot(n, "trash" if action == "lotdel" else "keep")
            return
        post = self.state.post_by_number(n)
        if post is None or post["status"] == "done":
            await interaction.response.send_message(f"#{n} est déjà traité.", ephemeral=True)
            return
        await interaction.response.defer()  # accusé de réception immédiat, sans message
        if action == "rsvp":
            await self.answer_invite(interaction, post, ["accept", "maybe", "decline"][i or 0])
            return
        if action == "att":
            await self.send_attachments(post)
            return
        if action == "blk":
            await self.thread_reply(post, f"🚫 Bloquer **{post['sender']}** ? Ses prochains mails iront directement à la "
                                          f"corbeille, et celui-ci aussi. Tu pourras annuler depuis le bilan du soir.",
                                    view=block_view(n, post["sender"]))
            return
        if action == "blkc":
            entry = post["sender"].lower() if not i else "@" + post["sender"].split("@")[-1].lower()
            self.state.add_rule("block", entry)
            note = await self.apply(post, "trash", close=False)
            await self.thread_reply(post, f"🚫 Règle ajoutée : les mails de **{entry}** iront à la corbeille. ({note})")
            await self.close_thread(post)
            return
        if action == "cal":
            await self.add_to_calendar(post)
            return
        if action == "full":
            try:
                await self.show_full_mail(post)
            except Exception as e:
                log.exception("Mail complet #%d", n)
                await self.thread_reply(post, f"⚠️ Impossible d'afficher le mail ({type(e).__name__}).")
            return
        if action in ("send", "confirm", "cancel"):
            if post["status"] == "replied" and action != "cancel":
                await self.tell(post, "Tu as déjà répondu à ce mail : rien n'est envoyé.", interaction)
                return
            try:
                if action == "send" and self.state.get(f"quick:{post['sender'].lower()}"):
                    d = await asyncio.to_thread(self.actions.draft_details, post["draft_id"])
                    await self.confirm_send(post, d["digest"], interaction)  # envoi en 1 clic accordé pour ce contact
                elif action == "send":
                    await self.ask_send(post, interaction)
                elif action == "confirm" and i is not None:
                    await self.confirm_send(post, i, interaction)
                else:
                    await self.tell(post, "Envoi annulé. Le brouillon reste prêt.", interaction)
            except Exception as e:
                log.exception("Envoi du mail #%d", n)
                await self.tell(post, f"⚠️ Envoi impossible ({type(e).__name__}). Rien n'est parti.", interaction)
            return
        if action == "redo":
            await self.dispatch_draft(post, "refais")
            return
        if action == "qr":
            choices = json.loads(self.state.get(f"qr:{n}") or "[]")
            if i is not None and i < len(choices):
                # Sens choisi par Victor parmi les suggestions du tri ; le brouillon reste à relire avant tout envoi.
                await self.dispatch_draft(post, f"Réponds dans ce sens, choisi par Victor : « {choices[i]} »")
            return
        if action in ("one", "all"):
            try:
                await self.set_recipients(post, action == "all")
            except Exception as e:
                log.exception("Erreur au changement de destinataires du mail #%d", n)
                await self.thread_reply(post, f"⚠️ Impossible de changer les destinataires ({type(e).__name__}).")
            return
        if action in ("f", "nf"):
            folders = post["folders"] or []
            try:
                if action == "nf":
                    name = self.state.get(f"newfolder:{post['gmail_id']}")
                    if name:
                        await self.move_to(post, name, create=True)
                elif i is not None and i < len(folders):
                    await self.move_to(post, folders[i])
            except Exception as e:
                log.exception("Erreur au rangement du mail #%d", n)
                await self.thread_reply(post, f"⚠️ Action impossible ({type(e).__name__}). Rien n'a été modifié.")
            return
        await self.dispatch_action(post, action)

    async def dispatch_action(self, post: dict, action: str) -> None:
        try:
            if action == "advice":
                if not await self.apply_advice(post):
                    await self.thread_reply(post, "Pas de conseil pour ce mail : choisis Garder, Corbeille, Répondre ou Ranger.")
            elif action == "keep":
                await self.apply(post, "keep")
            elif action == "trash":
                await self.apply(post, "trash")
            elif action == "draft":
                await self.handle_draft(post, "")
            elif action == "folder":
                await self.ask_folder(post)
        except llm.BudgetExceeded:
            await self.thread_reply(post, "Budget du jour atteint : je ne peux pas rédiger avant minuit.")
        except Exception as e:
            log.exception("Erreur sur l'action %s du mail #%d", action, post["n"])
            await self.thread_reply(post, f"⚠️ Action impossible ({type(e).__name__}). Rien n'a été modifié. Réessaie.")

    async def handle_draft(self, post: dict, instruction: str) -> None:
        """Crée ou réécrit le brouillon ; la carte affiche « J'écris… » pendant la rédaction, puis le brouillon."""
        n = post["n"]
        others, reply_all = await self.others_for(post), self.reply_all_for(post)
        if post.get("draft_msg_id") and not instruction:
            await self.show_draft(post, "✏️ Brouillon actuel")
            return
        self.state.set(f"writing:{n}", "1")
        await self.refresh(n)
        try:
            async with self.lock:
                did, dmid, tu, text = await asyncio.to_thread(pipeline.rewrite_draft, self.gmail, self.actions, post,
                                                              instruction, reply_all, self.state)
        except BaseException:
            self.state.set(f"writing:{n}", "")
            await self.refresh(n)
            raise
        self.state.set(f"writing:{n}", "")
        self.state.update_post(n, draft_id=did, draft_msg_id=dmid, tu=int(tu))
        self.state.set(f"drafttext:{n}", text)
        self.state.log_draft(n, post["sender"], post["subject"], proposed=text, instruction=instruction or None)
        await self.show_draft(self.state.post_by_number(n), "✏️ Brouillon réécrit" if instruction else "✏️ Brouillon prêt")

    async def dispatch_draft(self, post: dict, instruction: str) -> None:
        """Rédaction lancée depuis la carte (Autre version, Consigne, réponse rapide), avec ses erreurs."""
        try:
            await self.handle_draft(post, instruction)
        except llm.BudgetExceeded:
            await self.thread_reply(post, "Budget du jour atteint : je ne peux pas rédiger avant minuit.")
        except Exception as e:
            log.exception("Rédaction du mail #%d", post["n"])
            await self.thread_reply(post, f"⚠️ Brouillon non modifié ({type(e).__name__}). Réessaie.")

    async def set_recipients(self, post: dict, reply_all: bool) -> None:
        if not post.get("draft_id"):
            await self.handle_draft(post, "")  # pas encore de brouillon : on le crée d'abord
            post = self.state.post_by_number(post["n"])
        self.state.set(f"replyall:{post['n']}", "1" if reply_all else "0")
        msg = await asyncio.to_thread(self.gmail.get_message, post["gmail_id"])
        async with self.lock:
            did, dmid, others = await asyncio.to_thread(self.actions.set_reply_all, post["draft_id"], msg, reply_all)
        self.state.update_post(post["n"], draft_id=did, draft_msg_id=dmid)
        await self.show_draft(self.state.post_by_number(post["n"]), "✅ Destinataires changés")

    async def show_draft(self, post: dict, title: str, ping: bool = True) -> None:
        """Met le brouillon (tel qu'il est dans Gmail) sur la carte. S'il existe déjà un fil pour ce mail
        (consigne écrite dans le fil, anciens mails), l'aperçu y est aussi posté, sans notification."""
        others, reply_all = await self.others_for(post), self.reply_all_for(post)
        d = await asyncio.to_thread(self.actions.draft_details, post["draft_id"])
        self.state.set(f"drafttext:{post['n']}", strip_signature(d["text"]))
        await self.refresh(post["n"])
        if await self.existing_thread(post) is None:
            return
        head = f"{title} · À : {d['to']}" + (f" · Cc : {d['cc']}" if d["cc"] else "")
        text = (f"{head}\n{quoted(d['text'])}\n\nÉcris ici une consigne pour le modifier, « refais », "
                f"ou « envoie » quand c'est bon." + recipients_line(others, reply_all))
        await self.thread_reply(post, text, view=draft_view(post["n"], others, reply_all), ping=False)

    async def ask_send(self, post: dict, interaction=None) -> None:
        """Étape 1 de l'envoi : montre exactement ce qui partira et demande confirmation (à toi seul si tu as cliqué)."""
        if not post.get("draft_id"):
            await self.tell(post, "Pas encore de brouillon : clique sur Répondre ou écris une consigne.", interaction)
            return
        d = await asyncio.to_thread(self.actions.draft_details, post["draft_id"])
        text = (f"📤 **#{post['n']} · Envoyer ce mail ?**\nÀ : {d['to']}" + (f"\nCc : {d['cc']}" if d["cc"] else "")
                + f"\nObjet : {d['subject']}\n{quoted(d['text'])}")
        await self.tell(post, text, interaction, view=confirm_view(post["n"], d["digest"]))

    def sends_last_hour(self) -> list[float]:
        stamps = [float(x) for x in json.loads(self.state.get("send_stamps") or "[]") if time.time() - float(x) < 3600]
        return stamps

    async def confirm_send(self, post: dict, digest: int, interaction=None) -> None:
        """Étape 2 : envoi réel, seulement si le brouillon est identique à celui que tu as validé."""
        if self.state.get(f"sent:{post['n']}"):
            await self.tell(post, "Ce mail a déjà été envoyé.", interaction)
            return
        stamps = self.sends_last_hour()
        if len(stamps) >= config.MAX_SENDS_PER_HOUR:
            await self.tell(post, f"⚠️ Plafond de {config.MAX_SENDS_PER_HOUR} envois par heure atteint : "
                                  f"rien n'est parti. Réessaie plus tard ou envoie depuis Outlook.", interaction)
            return
        try:
            sent_text = strip_signature((await asyncio.to_thread(self.actions.draft_details, post["draft_id"]))["text"])
            async with self.lock:
                await asyncio.to_thread(self.actions.send_draft, post["draft_id"], digest)
        except DraftChanged:
            await self.tell(post, "⚠️ Le brouillon a changé depuis l'aperçu (modifié dans Outlook ?). "
                                  "Rien n'est parti. Voici la version actuelle :", interaction)
            await self.show_draft(post, "✏️ Brouillon actuel")
            await self.ask_send(post, interaction)
            return
        self.state.set(f"sent:{post['n']}", str(int(time.time())))
        self.state.log_draft(post["n"], post["sender"], post["subject"], sent=sent_text)
        try:
            await self.check_draft_readiness(post["sender"])
        except Exception:
            log.exception("Proposition d'envoi en 1 clic")
        self.state.set("send_stamps", json.dumps(stamps + [time.time()]))
        llm.log_sent(post)
        try:
            async with self.lock:
                await asyncio.to_thread(self.actions.keep_seen, post["gmail_id"])
        except Exception:
            log.warning("Mail #%d envoyé mais original non marqué lu", post["n"])
        self.state.update_post(post["n"], status="replied")
        await self.refresh(post["n"])  # la carte affiche « 📤 Répondu » et propose de ranger le mail
        await self.tell(post, "✅ **Envoyé.** Le mail d'origine est marqué lu. Range-le ou garde-le avec les boutons "
                              "de sa carte.", interaction)
        log.info("Mail #%d : réponse envoyée après confirmation", post["n"])

    async def show_full_mail(self, post: dict) -> None:
        msg = await asyncio.to_thread(self.gmail.get_message, post["gmail_id"])
        text = _full_text(msg).strip() or "(le corps du mail est vide)"
        text = "\n".join(line.rstrip() for line in text.split("\n"))
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        await self.thread_reply(post, f"📄 **Mail complet** de {post['sender_name']} · {post['subject'][:120]}\n"
                                      + quoted(text, limit=7000))

    async def ask_folder(self, post: dict) -> None:
        folders = post["folders"] or []
        self.state.set(f"awaiting_folder:{post['n']}", "1")
        try:
            all_folders = [f for f in await asyncio.to_thread(self.actions.user_folders) if f != config.FILTERED_FOLDER]
        except Exception:
            all_folders = []
        new_folder = self.state.get(f"newfolder:{post['gmail_id']}")
        intro = "📨 Dans quel dossier ?"
        if folders:
            intro += " Les boutons sont les dossiers qui collent le mieux à ce mail."
        if new_folder:
            intro += f" Aucun dossier ne convient vraiment : je peux créer « {new_folder} »."
        intro += ("\nSinon : choisis dans le menu, écris le nom d'un dossier (même approximatif), "
                  "ou écris « créer Nom » (ex. « créer Documents Utiles/Voiture ») pour en créer un.")
        await self.thread_reply(post, intro, view=folders_view(post["n"], folders, all_folders, new_folder))

    async def move_to(self, post: dict, folder: str, create: bool = False) -> None:
        if create:
            await asyncio.to_thread(self.actions.create_folder, folder)
        note = await self.apply(post, "move", folder, close=False)
        await self.note(post, f"✅ {'Dossier créé, ' if create else ''}{note}")
        self.state.set(f"awaiting_folder:{post['n']}", "0")
        await self.close_thread(post)

    async def on_folder_pick(self, interaction: discord.Interaction, n: int, step: str, value: str) -> None:
        if interaction.user.id != config.OWNER_USER_ID:
            await interaction.response.send_message("Réservé au propriétaire.", ephemeral=True)
            return
        post = self.state.post_by_number(n)
        if post is None or post["status"] == "done":
            await interaction.response.send_message(f"#{n} est déjà traité.", ephemeral=True)
            return
        await interaction.response.defer()
        log.info("Choix de dossier (%s) sur #%s", step, n)
        try:
            all_folders = await asyncio.to_thread(self.actions.user_folders)
            if step == "cat":
                items = folder_tree(all_folders).get(value, [])
                if items == [value]:
                    await self.move_to(post, value)
                elif items:
                    # Visible de toi seul, sous la carte : pas de fil ni de notification.
                    await interaction.followup.send(f"📂 #{n} · dans **{value}** :", view=subfolders_view(n, items),
                                                    ephemeral=True)
                    await self.refresh(n)  # remet le menu de la carte à zéro
                return
            if value in all_folders:
                await self.move_to(post, value)
        except Exception as e:
            log.exception("Erreur au rangement du mail #%d", n)
            await self.thread_reply(post, f"⚠️ Action impossible ({type(e).__name__}). Rien n'a été modifié.")

    # ---------- messages écrits ----------

    async def on_message(self, message: discord.Message) -> None:
        if message.author.id != config.OWNER_USER_ID or message.author.bot:
            return
        ch = message.channel
        if isinstance(ch, discord.Thread) and ch.parent_id == config.DISCORD_CHANNEL_ID:
            if str(ch.id) == self.state.get("side:filtered"):
                await self.on_filtered_command(message)
                return
            if str(ch.id) == self.state.get("side:reminders"):
                await self.on_reminders_command(message)
                return
            post = self.state.post_by_discord(ch.id)
            if post:
                await self.on_thread_message(post, message.content.strip())
            return
        if ch.id == config.DISCORD_CHANNEL_ID:
            await self.on_command(message)

    async def on_thread_message(self, post: dict, text: str) -> None:
        try:
            if post["status"] == "awaiting_folder" or self.state.get(f"awaiting_folder:{post['n']}") == "1":
                folder = None
                low = text.lower()
                for prefix in ("créer ", "creer ", "crée ", "cree ", "nouveau dossier ", "nouveau "):
                    if low.startswith(prefix):
                        name = llm.clean_folder_name(text[len(prefix):])
                        if not name:
                            await self.thread_reply(post, "Nom de dossier invalide (60 caractères au plus, sans symbole).")
                            return
                        existing = await asyncio.to_thread(self.actions.user_folders)
                        await self.move_to(post, name, create=name not in existing)
                        return
                if text.isdigit() and 1 <= int(text) <= len(post["folders"]):
                    folder = post["folders"][int(text) - 1]
                else:
                    found = await asyncio.to_thread(self.actions.find_folders, text)
                    if len(found) == 1:
                        folder = found[0]
                    elif len(found) > 1:
                        await self.thread_reply(post, "Plusieurs dossiers correspondent : " + " · ".join(found[:8]) + ". Précise le nom.")
                        return
                    else:
                        await self.thread_reply(post, f"Aucun dossier ne correspond à « {text[:50]} ». Réessaie, ou "
                                                      f"écris « créer {text[:50]} » pour le créer.")
                        return
                note = await self.apply(post, "move", folder, close=False)
                await self.thread_reply(post, f"✅ {note}")
                await self.close_thread(post)
            elif post["status"] != "done" and text.lower().strip(" !.") in SEND_WORDS:
                if post["status"] == "replied":
                    await self.thread_reply(post, "Tu as déjà répondu à ce mail : rien n'est envoyé.")
                else:
                    await self.ask_send(post)
            elif post["status"] != "done":
                await self.handle_draft(post, text)
        except llm.BudgetExceeded:
            await self.thread_reply(post, "Budget du jour atteint : je ne peux pas rédiger avant minuit.")
        except Exception as e:
            log.exception("Erreur dans le fil du mail #%d", post["n"])
            await self.thread_reply(post, f"⚠️ Impossible ({type(e).__name__}). Rien n'a été modifié.")

    async def on_command(self, message: discord.Message) -> None:
        text = message.content.strip().lower()
        ch = self.channel()
        if text in ("progrès", "progres", "où en es-tu", "ou en es-tu"):
            for part in chunks(learn.progress_report(self.state)):
                await ch.send(part)
            return
        if text in ("ménage", "menage", "grand ménage", "grand menage"):
            await self.send_sweep(manual=True)
            return
        if text == "autonomie":
            autos = [(k, self.state.get(f"auto:{k}")) for k in self.state.keys_with_prefix("auto:")]
            await ch.send("🤖 Autonomie : " + (", ".join(f"{k} → {v}" for k, v in autos) or "aucune pour l'instant")
                          + "\n« retire autonomie adresse » pour en retirer une.")
            return
        m = re.fullmatch(r"retire autonomie\s+dossier\s+(.+)", message.content.strip(), re.I)
        if m:
            name = m.group(1).strip()
            keys = [k for k in self.state.keys_with_prefix("auto:dossier:") if k.lower() == name.lower()]
            for k in keys:
                self.state.set(f"auto:dossier:{k}", "")
            await ch.send(f"Autonomie retirée pour le dossier {name}." if keys else f"Pas d'autonomie pour le dossier {name}.")
            return
        m = re.fullmatch(r"retire autonomie\s+(\S+)", text)
        if m:
            if m.group(1) == "agenda":
                self.state.set("auto_cal", "")
            self.state.set(f"quick:{m.group(1)}", "")
            self.state.set(f"auto:{m.group(1)}", "")
            await ch.send(f"Autonomie retirée pour {m.group(1)}.")
            return
        if text == "style":
            rules = self.state.style_rules()
            await ch.send("📝 Règles de style actives :\n" + ("\n".join(f"{r['id']}. {r['text']}" for r in rules) or "aucune")
                          + "\n« oublie règle N » pour en retirer une.")
            return
        m = re.fullmatch(r"oublie r[èe]gle\s+(\d+)", text)
        if m:
            self.state.set_style_rule(int(m.group(1)), "rejected")
            await ch.send(f"Règle {m.group(1)} retirée.")
            return
        if text in ("règles", "regles"):
            blk, keep = self.state.rules("block"), self.state.rules("keep")
            await ch.send("🚫 Bloqués : " + (", ".join(blk) or "aucun") + "\n📌 Toujours retenus : " + (", ".join(keep) or "aucun")
                          + "\nPour annuler : « débloque adresse » ou « oublie adresse ».")
            return
        m = re.fullmatch(r"(débloque|debloque|oublie)\s+(\S+)", text)
        if m:
            kind = "block" if m.group(1) != "oublie" else "keep"
            self.state.remove_rule(kind, m.group(2))
            await ch.send(f"Règle retirée : {m.group(2)}.")
            return
        m = re.fullmatch(r"ok\s+tout(?:\s+sauf\s+([\d,\s#]+))?", text)
        m2 = re.fullmatch(r"ok\s+([\d,\s#]+)", text)
        if m or m2:
            excluded = set(int(x) for x in re.findall(r"\d+", (m.group(1) or "") if m else ""))
            only = set(int(x) for x in re.findall(r"\d+", m2.group(1))) if m2 else None
            await ch.send(await self.apply_all(excluded, only))
            return
        m = re.fullmatch(r"(retiens|retenir|garde|bloque|bloquer|annule)\s+#?(\d+)", text)
        if m:
            await self.on_filtered_command(message)  # numéros du bilan du soir
            return
        if re.fullmatch(r"archive\s+(tout(\s+sauf\s+[\d,\s]+)?|[\d,\s]+)", text):
            await self.on_reminders_command(message)  # numéros du grand ménage
            return
        m = re.fullmatch(r"(supprime|déplace|deplace|répond|repond)\s+(?:le\s+|au\s+)?#?(\d+)(?:\s+dans\s+(.+))?", message.content.strip(), re.I)
        if m:
            verb, n, rest = m.group(1).lower(), int(m.group(2)), (m.group(3) or "").strip()
            post = self.state.post_by_number(n)
            if not post or post["status"] == "done":
                await ch.send(f"#{n} introuvable ou déjà traité.")
                return
            if verb == "supprime":
                await ch.send(f"#{n} : {await self.apply(post, 'trash')}")
            elif verb in ("déplace", "deplace"):
                found = await asyncio.to_thread(self.actions.find_folders, rest) if rest else []
                if len(found) != 1:
                    await ch.send(f"Dossier « {rest} » introuvable ou ambigu pour #{n}." if rest else f"Précise le dossier : « déplace le {n} dans … ».")
                    return
                await ch.send(f"#{n} : {await self.apply(post, 'move', found[0])}")
            else:
                await self.handle_draft(post, rest or "Réponds de manière adaptée.")
            return
        await ch.send("Commande non comprise. Possibles : « ok tout », « ok tout sauf 2, 5 », « ok 3, 4 », « supprime le 3 », « déplace le 3 dans voyages », « répond au 3 », « retiens 3 » / « bloque 3 » / « annule 3 » (bilan du soir), « ménage » / « archive tout » (grand ménage), « règles », « autonomie », « style », « progrès ».")


def run(state: State) -> None:
    bot = AgentMailBot(state)
    bot.run(config.DISCORD_BOT_TOKEN, log_handler=None)
