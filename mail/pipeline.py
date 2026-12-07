"""Traitement d'un mail retenu : historique, tri, brouillon. Code synchrone (appelé hors de la boucle Discord)."""

import logging
import unicodedata
from email.utils import parseaddr

from googleapiclient.errors import HttpError

from . import config, learn, llm
from .gmail_client import (Gmail, GmailActions, HistoryExpired, attachments, calendar_invite, header,
                           unsubscribe_info)
from .prefilter import clean_body, is_ignorable, quoted_context, sender_address
from .state import State

log = logging.getLogger("agent-mail")

# Raisons du pré-filtre qui envoient un mail dans le lot « à supprimer » sans appel au modèle (pubs, listes, réseaux).
LOT_REASONS = ("catégorie Promotions", "catégorie Réseaux sociaux", "en-tête List-Unsubscribe", "Precedence")


def detect_new(gmail: Gmail, state: State) -> list[str]:
    """Identifiants des nouveaux mails, en code pur. Liste vide = aucun appel au modèle."""
    history_id = state.get_history_id()
    if history_id is None:
        state.set_history_id(gmail.current_history_id())
        ids = gmail.fallback_unread()
        log.info("Premier démarrage : %d mail(s) non lu(s) des dernières 24 h à examiner", len(ids))
        return ids
    try:
        ids, latest = gmail.history_since(history_id)
    except HistoryExpired:
        log.warning("historyId expiré : repli sur les non-lus des dernières 24 h")
        state.set_history_id(gmail.current_history_id())
        return gmail.fallback_unread()
    state.set_history_id(latest)
    return ids


def startup_recovery(gmail: Gmail, state: State) -> None:
    """Au démarrage : remet en file les non-lus des dernières 24 h jamais traités (filet de sécurité)."""
    if state.get_history_id() is None:
        return  # premier démarrage : detect_new s'en charge
    missed = [i for i in gmail.fallback_unread() if not state.is_processed(i)]
    if missed:
        log.info("Reprise : %d non-lu(s) des dernières 24 h jamais traité(s)", len(missed))
        state.set_pending(list(dict.fromkeys(state.get_pending() + missed)))


def requeue_failed(state: State, mid: str, max_tries: int = 3) -> bool:
    """Remet un mail en échec dans la file. Renvoie False s'il est abandonné après max_tries essais."""
    tries = int(state.get(f"retry:{mid}") or 0) + 1
    state.set(f"retry:{mid}", str(tries))
    if tries >= max_tries:
        state.mark_processed(mid, "erreur", f"abandonné après {tries} essais")
        return False
    state.set_pending(list(dict.fromkeys(state.get_pending() + [mid])))
    return True


def next_batch(gmail: Gmail, state: State) -> list[str]:
    candidates = state.get_pending() + detect_new(gmail, state)
    ids = list(dict.fromkeys(i for i in candidates if not state.is_processed(i)))
    batch, rest = ids[: config.MAX_PER_RUN], ids[config.MAX_PER_RUN :]
    state.set_pending(rest)
    if rest:
        log.warning("%d nouveaux mails : %d examinés maintenant, %d au prochain passage", len(ids), len(batch), len(rest))
    return batch


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return " ".join(s.replace("-", " ").split())


def greeting_for(sender: str, name: str = "") -> str | None:
    """Ouverture personnalisée (ex. « Salut Papa »), par adresse, domaine ou nom affiché."""
    sender, nname = sender.strip().lower(), _norm(name)
    for key, greeting in config.GREETINGS:
        k = key.strip().lower()
        if (k.startswith("@") and sender.endswith(k)) or sender == k or (nname and nname == _norm(key)):
            return greeting
    return None


def is_family(sender: str, name: str = "") -> bool:
    """Adresse exacte, domaine entier si l'entrée commence par « @ », ou contact avec ouverture personnalisée."""
    if greeting_for(sender, name):
        return True
    sender = sender.strip().lower()
    for entry in config.FAMILY_EMAILS:
        entry = entry.strip().lower()
        if entry.startswith("@") and sender.endswith(entry):
            return True
        if sender == entry:
            return True
    return False


def with_signature(body: str, family: bool) -> tuple[str, str]:
    """Brouillon en texte brut et en HTML. La signature accepte **gras** et *italique*."""
    from .gmail_client import markup_to_html, markup_to_plain, text_to_html

    if family or not config.SIGNATURE:
        return body, f'<div dir="ltr">{text_to_html(body)}</div>'
    plain = f"{body}\n\n{markup_to_plain(config.SIGNATURE)}"
    html = f'<div dir="ltr">{text_to_html(body)}<br><br>{markup_to_html(config.SIGNATURE)}</div>'
    return plain, html


def with_context(msg: dict, body: str, actions: GmailActions | None = None) -> str:
    out = body
    ctx = quoted_context(msg)
    if ctx:
        out += f"\n\n[Messages cités ou transférés sous ce mail]\n{ctx}"
    if actions is not None:
        th = actions.thread_context(msg)
        if th:
            out += f"\n\n[Échanges précédents de cette conversation]\n{th}"
    return out


REGENERATE = {"refais", "refait", "recommence", "nouveau", "nouvelle version", "régénère", "regenere", "autre"}


def advice_options(history: dict) -> list[str]:
    opts = ["Garder", "Corbeille", "Répondre"]
    opts += [f"Ranger dans {f}" for f in list(history.get("folders", {}))[:3]]
    return opts + ["Pas de conseil"]


def rule_match(sender: str, entries: list[str]) -> str | None:
    sender = sender.lower()
    for e in entries:
        if (e.startswith("@") and sender.endswith(e)) or sender == e:
            return e
    return None


def _today() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")


def process(gmail: Gmail, actions: GmailActions | None, state: State, mid: str, dry_run: bool,
            force: bool = False) -> dict | None:
    """Renvoie les données du message Discord à poster, ou None si le mail est écarté."""
    try:
        msg = gmail.get_message(mid)
    except HttpError as e:
        if e.resp.status == 404:  # supprimé entre sa détection et sa lecture (brouillon, suppression définitive…)
            log.info("disparu  %s  (supprimé avant lecture)", mid)
            state.mark_processed(mid, "ignoré", "disparu avant lecture")
            return None
        raise
    if "INBOX" not in msg.get("labelIds", []):
        state.mark_processed(mid, "ignoré", "plus dans la boîte de réception")
        return None
    ignore, reason = is_ignorable(msg)
    sender = sender_address(msg)
    subject_ = header(msg, "Subject") or "(sans objet)"
    if not force:
        blocked = rule_match(sender, state.rules("block"))
        if blocked and not dry_run and actions is not None:
            actions.trash(mid)  # règle posée par Victor depuis Discord
            log.info("bloqué   %s  %-35s  règle %s → corbeille", mid, sender, blocked)
            state.mark_processed(mid, "bloqué", f"règle {blocked}")
            state.log_filtered(_today(), {"mid": mid, "sender": sender, "subject": subject_[:120],
                                          "reason": f"bloqué ({blocked}), mis à la corbeille"})
            return None
        if ignore and rule_match(sender, state.rules("keep")):
            ignore, reason = False, "toujours retenu (règle Discord)"
        if ignore and reason in ("envoyé par moi", "spam ou corbeille"):
            log.info("ignoré   %s  %-35s  %s", mid, sender, reason)
            state.mark_processed(mid, "ignoré", reason)
            return None
        if ignore and reason.startswith(LOT_REASONS):
            # Pub, newsletter, réseau social : pas de modèle, le mail rejoint la carte « lot » (tu valides d'un clic).
            log.info("lot      %s  %-35s  %s", mid, sender, reason)
            if dry_run:
                state.mark_processed(mid, "lot (dry-run)", reason)
                return None
            state.mark_processed(mid, "lot", reason)
            item = {"lot": True, "gmail_id": mid, "sender": sender,
                    "sender_name": parseaddr(header(msg, "From"))[0] or sender, "subject": subject_,
                    "reason": reason, "unsub": unsubscribe_info(msg), "advice": "Corbeille", "state": "inutile",
                    "sensitive": False, "kind": "pub"}
            auto = state.get(f"auto:{sender.lower()}")
            if auto:
                item["auto_action"] = auto  # autonomie accordée par Victor pour cet expéditeur
            return item
        # Les autres mails automatiques (notifications, factures, no-reply) passent par le tri, comme les autres.
    else:
        reason = "retenu à ta demande"
    body = clean_body(msg)
    subject = header(msg, "Subject") or "(sans objet)"
    log.info("RETENU   %s  %-35s  %s, corps nettoyé : %d caractères", mid, sender, reason, len(body))
    if dry_run:
        state.mark_processed(mid, "retenu (dry-run)", reason)
        return None

    name = parseaddr(header(msg, "From"))[0] or sender
    post = {
        "gmail_id": mid, "sender": sender, "sender_name": name, "subject": subject,
        "state": "info", "summary": "", "advice": "Pas de conseil", "advice_reason": "", "reply_hint": "",
        "sensitive": False, "folders": [], "draft_id": None, "draft_msg_id": None, "tu": None,
        "thread_id": msg.get("threadId"),
        "others": GmailActions.other_recipients(msg), "event": None,
        "attachments": [{k: a[k] for k in ("name", "id", "size")} for a in attachments(msg)],
        "unsub": unsubscribe_info(msg), "kind": "autre", "quick_replies": [],
    }
    try:
        post["invite"] = calendar_invite(gmail, msg)
    except Exception:
        post["invite"] = None
    if post["invite"]:
        from .ics import fmt as _fmt
        inv = post["invite"]
        body = (body + f"\n\n[Invitation calendrier jointe : « {inv['title']} », {_fmt(inv)}, "
                f"organisée par {inv['organizer']}{' — ANNULÉE' if inv['cancelled'] else ''}]").strip()
    history = actions.sender_history(sender)
    learned = learn.past_folders(state, sender)
    post["folders"] = list(dict.fromkeys(learned + list(history.get("folders", {}))))[:3]
    options = advice_options(history)
    for f in learned[:3]:
        if f"Ranger dans {f}" not in options:
            options.insert(-1, f"Ranger dans {f}")
    try:
        try:
            all_folders = [f for f in actions.user_folders() if f != config.FILTERED_FOLDER]
        except Exception:
            all_folders = []
        t = llm.triage(mid, sender, subject, with_context(msg, body), history, options,
                       past=learn.past_for_prompt(state, sender), folders=all_folders)
        # Dossiers proposés : d'abord ceux qui collent au sujet du mail, puis les habitudes de l'expéditeur.
        post["folders"] = list(dict.fromkeys(t.get("folders", []) + post["folders"]))[:3]
        if t.get("new_folder"):
            state.set(f"newfolder:{mid}", t["new_folder"])
        post.update({k: t[k] for k in ("state", "summary", "advice", "advice_reason", "reply_hint", "sensitive", "event",
                                       "from_label", "short_title", "kind", "quick_replies")})
        if post.get("invite"):
            post["event"] = None  # l'invitation a ses propres boutons (accepter / refuser)
        auto_key = next((k for k in (f"auto:{sender.lower()}", f"auto:type:{t['kind']}") if state.get(k)), None)
        auto = state.get(auto_key) if auto_key else None
        folder = t["advice"].removeprefix("Ranger dans ") if t["advice"].startswith("Ranger dans ") else None
        if auto and not t["sensitive"] and t["state"] not in ("action", "suspect") and not t["needs_reply"]:
            post["auto_action"] = auto  # autonomie accordée par Victor pour cet expéditeur
            post["auto_key"] = auto_key
        elif (folder and state.get(f"auto:dossier:{folder}") and t["state"] not in ("action", "suspect")
              and not t["needs_reply"] and not post.get("invite") and not post.get("event")):
            # Autonomie par dossier accordée par Victor : seulement RANGER (même un mail sensible, jamais le supprimer).
            post["auto_action"] = t["advice"]
            post["auto_key"] = f"auto:dossier:{folder}"
        elif (not force and t["state"] == "inutile" and t["advice"] == "Corbeille" and not t["sensitive"]
              and not t["needs_reply"] and not post.get("invite") and not post.get("event")):
            post["lot"] = True  # sans intérêt d'après le tri : rejoint le lot « à supprimer »
            post["reason"] = "jugé sans intérêt"
        elif t["needs_reply"] and t["state"] != "suspect":
            family = is_family(sender, name)
            register, samples, last_days = actions.register(sender, name)
            d = llm.draft(mid, sender, subject, with_context(msg, body, actions), samples, family,
                          register=register, last_days=last_days, opening=greeting_for(sender, name),
                          examples=state.draft_pairs(sender, 2),
                          style_rules=[r["text"] for r in state.style_rules()])
            post["draft_text"] = d["body"]
            post["draft_id"], post["draft_msg_id"] = actions.create_draft(msg, *with_signature(d["body"], family))
            post["tu"] = d["tu"]
    except llm.BudgetExceeded:
        post["summary"] = "Budget du jour atteint : pas de résumé ni de brouillon. Réagis comme d'habitude."
        log.warning("Budget quotidien atteint (%.2f $)", config.DAILY_BUDGET_USD)
    state.mark_processed(mid, "retenu", reason)
    return post


from .gmail_client import markup_to_plain  # noqa: E402


def rewrite_draft(gmail: Gmail, actions: GmailActions, post: dict, instruction: str,
                  reply_all: bool = False, state: State | None = None) -> tuple[str, str, bool, str]:
    """Crée ou réécrit le brouillon d'un mail selon la consigne de Victor."""
    msg = gmail.get_message(post["gmail_id"])
    family = is_family(post["sender"], post.get("sender_name") or "")
    previous = ""
    if instruction.strip().lower().rstrip(" !.") in REGENERATE:
        instruction = ""  # « refais » : on repart de zéro, sans s'inspirer de l'ancien brouillon
    elif post.get("draft_id") and instruction:
        try:
            dr = gmail.svc.users().drafts().get(userId="me", id=post["draft_id"], format="full").execute()
            previous = clean_body(dr["message"], max_chars=3000)
            sig = config.SIGNATURE and markup_to_plain(config.SIGNATURE)
            if sig and sig in previous:
                previous = previous.split(sig)[0].strip()
        except Exception:
            previous = ""
    if reply_all and actions.other_recipients(msg):
        instruction = (instruction + " " if instruction else "") + \
            "(La réponse part à tous les destinataires : adresse-toi à eux si c'est naturel.)"
    register, samples, last_days = actions.register(post["sender"], post.get("sender_name") or "")
    d = llm.draft(post["gmail_id"], post["sender"], post["subject"], with_context(msg, clean_body(msg), actions),
                  samples, family, instruction=instruction, previous=previous, register=register, last_days=last_days,
                  opening=greeting_for(post["sender"], post.get("sender_name") or ""),
                  examples=state.draft_pairs(post["sender"], 2) if state else None,
                  style_rules=[r["text"] for r in state.style_rules()] if state else None)
    plain, html = with_signature(d["body"], family)
    if post.get("draft_id"):
        did, dmid = actions.update_draft(post["draft_id"], msg, plain, html, reply_all)
    else:
        did, dmid = actions.create_draft(msg, plain, html, reply_all)
    return did, dmid, d["tu"], d["body"]


def make_relance(gmail: Gmail, actions: GmailActions, state: State, cand: dict) -> dict | None:
    """Prépare une relance (brouillon) pour un mail envoyé par Victor resté sans réponse. Rien n'est envoyé."""
    msg = gmail.get_message(cand["message_id"])
    to_name, to_addr = parseaddr(header(msg, "To"))
    if not to_addr:
        return None
    body = clean_body(msg, max_chars=2500)
    family = is_family(to_addr, to_name)
    register, samples, last_days = actions.register(to_addr, to_name)
    d = llm.draft(cand["message_id"], to_addr, header(msg, "Subject") or "", body, samples, family,
                  instruction=(f"Ce mail est le MIEN (Victor), envoyé il y a {cand['days']} jours, resté sans réponse. "
                               f"Rédige une relance courte et cordiale, sans reproche, qui rappelle l'objet en une phrase."),
                  register=register, last_days=0, opening=greeting_for(to_addr, to_name),
                  examples=state.draft_pairs(to_addr, 2), style_rules=[r["text"] for r in state.style_rules()])
    plain, html = with_signature(d["body"], family)
    draft_id, draft_msg_id = actions.create_draft(msg, plain, html)
    return {
        "gmail_id": cand["message_id"], "sender": to_addr.lower(), "sender_name": to_name or to_addr,
        "subject": header(msg, "Subject") or "(sans objet)", "state": "action",
        "summary": f"Tu lui as écrit il y a {cand['days']} jours, sans réponse. Relance prête.",
        "advice": "Répondre", "advice_reason": "pas de réponse", "reply_hint": "",
        "sensitive": False, "folders": [], "draft_id": draft_id, "draft_msg_id": draft_msg_id, "tu": d["tu"],
        "thread_id": msg.get("threadId"), "others": [], "event": None, "attachments": [], "unsub": None,
        "kind": "relance", "relance": True, "draft_text": d["body"],
        "from_label": "", "short_title": "Relance " + (header(msg, "Subject") or "")[:40],
    }
