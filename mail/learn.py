"""Apprentissage : mémoire de tes décisions, mesure de la confiance, propositions d'autonomie. Code pur."""

import difflib
import json
import time

from . import config
from .state import State

ACTION_LABEL = {"keep": "Garder", "trash": "Corbeille"}


def action_label(action: str, folder: str | None = None, replied: bool = False) -> str:
    if replied:
        return "Répondre"
    if action == "move":
        return f"Ranger dans {folder}"
    return ACTION_LABEL.get(action, action)


def past_for_prompt(state: State, sender: str, limit: int = 5) -> list[str]:
    return [d["action"] + (" (auto)" if d["auto"] else "") for d in state.decisions_for(sender, limit)]


def past_folders(state: State, sender: str) -> list[str]:
    out = []
    for d in state.decisions_for(sender, 20):
        if d["action"].startswith("Ranger dans "):
            f = d["action"].removeprefix("Ranger dans ")
            if f not in out:
                out.append(f)
    return out


def autonomy_candidate(state: State, sender: str) -> str | None:
    """Action à proposer en autonomie si les N dernières décisions (manuelles) sont identiques, sinon None."""
    n = config.AUTONOMY_THRESHOLD
    if state.get(f"auto:{sender.lower()}"):
        return None
    ds = [d for d in state.decisions_for(sender, 50) if not d["auto"]][:n]
    if len(ds) < n or any(d["sensitive"] or d["state"] in ("action", "suspect") for d in ds):
        return None
    actions = {d["action"] for d in ds}
    if len(actions) != 1:
        return None
    action = actions.pop()
    if action == "Répondre":
        return None  # les réponses restent toujours à toi
    declined_at = state.get(f"auto_declined:{sender.lower()}")
    total = len([d for d in state.decisions_for(sender, 1000) if not d["auto"]])
    if declined_at is not None and total < int(declined_at) + n:
        return None  # refusé : on attend N nouvelles décisions avant de redemander
    return action


# Types de mails pour lesquels l'autonomie peut être proposée (jamais pour les échanges humains).
KIND_AUTONOMY = {"livraison", "facture", "code", "newsletter", "notification", "confirmation"}
KIND_LABEL = {"livraison": "suivis de livraison", "facture": "factures et reçus", "code": "codes de vérification",
              "newsletter": "newsletters", "notification": "notifications automatiques",
              "confirmation": "confirmations (commandes, réservations)"}


def kind_candidate(state: State, kind: str) -> str | None:
    """Action à proposer pour TOUT un type de mail si tes N dernières décisions sur ce type sont identiques."""
    if kind not in KIND_AUTONOMY or state.get(f"auto:type:{kind}"):
        return None
    n = config.AUTONOMY_THRESHOLD
    ds = [d for d in state.decisions_for_kind(kind, 100) if not d["auto"]][:n]
    if len(ds) < n or any(d["sensitive"] or d["state"] in ("action", "suspect") for d in ds):
        return None
    actions = {d["action"] for d in ds}
    if len(actions) != 1 or "Répondre" in actions:
        return None
    declined_at = state.get(f"auto_declined:type:{kind}")
    total = len([d for d in state.decisions_for_kind(kind, 1000) if not d["auto"]])
    if declined_at is not None and total < int(declined_at) + n:
        return None
    return actions.pop()


# ---------- autonomie par dossier : « quand je propose ce dossier, j'ai raison » ----------

FOLDER_STREAK = 5  # rangements d'affilée dans le dossier que l'agent proposait, avant de proposer l'autonomie


def folder_streak(state: State, folder: str) -> int:
    """Nombre de fois d'affilée (les plus récentes) où tu as rangé dans « folder » exactement ce que l'agent y
    proposait. Une seule erreur (il proposait ce dossier et tu as fait autre chose, ou l'inverse) remet à zéro."""
    r = f"Ranger dans {folder}"
    streak = 0
    for d in state.decisions_for_folder(r, 50):
        if d["auto"]:
            continue
        if d["state"] == "suspect" or d["advice"] != r or d["action"] != r:
            break
        streak += 1
    return streak


def folder_candidate(state: State, folder: str) -> bool:
    """Vrai s'il faut te proposer l'autonomie pour ce dossier (5 bons rangements d'affilée, pas déjà accordée,
    et pas refusée il y a moins de 5 nouveaux rangements)."""
    if not folder or state.get(f"auto:dossier:{folder}"):
        return False
    streak = folder_streak(state, folder)
    if streak < FOLDER_STREAK:
        return False
    declined_at = state.get(f"auto_declined:dossier:{folder}")
    total = len([d for d in state.decisions_for_folder(f"Ranger dans {folder}", 1000) if not d["auto"]])
    return declined_at is None or total >= int(declined_at) + FOLDER_STREAK


def folder_total(state: State, folder: str) -> int:
    return len([d for d in state.decisions_for_folder(f"Ranger dans {folder}", 1000) if not d["auto"]])


# ---------- mails périssables (codes, livraisons) : corbeille après quelques jours ----------

PERISH_DAYS = {"code": 1, "livraison": 3}
_CODE_RE = None
_DELIV_RE = None


def perishable_kind(subject: str, kind: str = "") -> str | None:
    """Type périssable d'un mail, d'après le tri (kind) ou, pour les mails écartés, d'après l'objet."""
    import re
    global _CODE_RE, _DELIV_RE
    if kind in PERISH_DAYS:
        return kind
    if _CODE_RE is None:
        _CODE_RE = re.compile(r"\b(code|v[ée]rification|verification|otp|connexion|sign[- ]?in|login|"
                              r"mot de passe à usage unique|one[- ]time)\b", re.I)
        _DELIV_RE = re.compile(r"\b(colis|livraison|livr[ée]|exp[ée]di[ée]|en route|shipped|delivery|delivered|"
                               r"tracking|suivi de (votre )?commande)\b", re.I)
    if _CODE_RE.search(subject or ""):
        return "code"
    if _DELIV_RE.search(subject or ""):
        return "livraison"
    return None


def schedule_perish(state: State, mid: str, sender: str, subject: str, kind: str) -> None:
    items = json.loads(state.get("perish") or "[]")
    if any(x["mid"] == mid for x in items):
        return
    due = int(time.time()) + PERISH_DAYS[kind] * 86400
    items.append({"mid": mid, "sender": sender, "subject": subject[:120], "kind": kind, "due": due})
    state.set("perish", json.dumps(items[-500:], ensure_ascii=False))


def due_perish(state: State) -> list[dict]:
    items = json.loads(state.get("perish") or "[]")
    now = time.time()
    due = [x for x in items if x["due"] <= now]
    state.set("perish", json.dumps([x for x in items if x["due"] > now], ensure_ascii=False))
    return due


# ---------- désinscription : expéditeurs dont tu ne lis jamais rien ----------

def count_unwanted(state: State, sender: str, unsub: dict | None) -> None:
    """Compte les mails jetés ou écartés d'un expéditeur qui propose une désinscription en un clic."""
    if not unsub:
        return
    key = f"unsub:{sender.lower()}"
    cur = json.loads(state.get(key) or "null") or {"count": 0}
    cur.update({"count": cur["count"] + 1, **unsub})
    state.set(key, json.dumps(cur))


def unsubscribe_candidates(state: State, threshold: int = 5) -> list[tuple[str, dict]]:
    out = []
    for sender in state.keys_with_prefix("unsub:"):
        data = json.loads(state.get(f"unsub:{sender}") or "null")
        if (data and data.get("count", 0) >= threshold and not data.get("offered") and not data.get("done")):
            out.append((sender, data))
    return out[:5]


def similarity(a: str, b: str) -> float:
    norm = lambda s: " ".join((s or "").split()).lower()
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def dashboard(state: State, days: int = 7) -> str:
    since = int(time.time()) - days * 86400
    ds = [d for d in state.decisions_since(since) if not d["auto"]]
    agree = sum(1 for d in ds if d["advice"] == d["action"])
    auto = [d for d in state.decisions_since(since) if d["auto"]]
    pairs = state.draft_pairs(limit=200, since=since)
    same = sum(1 for p in pairs if similarity(p["proposed"], p["sent"]) >= 0.97)
    small = sum(1 for p in pairs if 0.85 <= similarity(p["proposed"], p["sent"]) < 0.97)
    autos = [k for k in state.keys_with_prefix("auto:")]
    lines = [f"📈 **Apprentissage, {days} derniers jours**"]
    lines.append(f"• Conseils suivis : {agree}/{len(ds)}" + (f" ({100 * agree // len(ds)} %)" if ds else ""))
    if pairs:
        lines.append(f"• Brouillons envoyés tels quels : {same}/{len(pairs)} · avec petites retouches : {small}/{len(pairs)}")
    lines.append(f"• Expéditeurs en autonomie : {len(autos)} · mails traités seuls : {len(auto)}")
    lines.append(f"• Règles de style actives : {len(state.style_rules())}")
    return "\n".join(lines)


# ---------- autres étapes : brouillons (envoi en 1 clic) et agenda ----------

QUICK_SEND_STREAK = 5
CAL_STREAK = 5


def draft_streak(state: State, sender: str) -> int:
    """Nombre de brouillons consécutifs (les plus récents) envoyés tels quels à ce contact."""
    k = 0
    for p in state.draft_pairs(sender, limit=50):
        if similarity(p["proposed"], p["sent"]) >= 0.97 and not [x for x in json.loads(p["instructions"] or "[]") if x]:
            k += 1
        else:
            break
    return k


def quick_send_candidate(state: State, sender: str) -> bool:
    s = sender.lower()
    if state.get(f"quick:{s}") or state.get(f"offer_open:quick:{s}"):
        return False
    declined = state.get(f"declined:quick:{s}")
    streak = draft_streak(state, s)
    return streak >= QUICK_SEND_STREAK and (declined is None or streak >= int(declined) + QUICK_SEND_STREAK)


def record_cal_outcome(state: State, added: bool) -> None:
    cur = json.loads(state.get("cal_outcomes") or "[]")[-19:]
    state.set("cal_outcomes", json.dumps(cur + [bool(added)]))


def cal_streak(state: State) -> int:
    k = 0
    for x in reversed(json.loads(state.get("cal_outcomes") or "[]")):
        if not x:
            break
        k += 1
    return k


def cal_candidate(state: State) -> bool:
    if state.get("auto_cal") or state.get("offer_open:agenda"):
        return False
    declined = state.get("declined:agenda")
    k = cal_streak(state)
    return k >= CAL_STREAK and (declined is None or k >= int(declined) + CAL_STREAK)


def progress_report(state: State) -> str:
    """Où en est l'agent, étape par étape : ce qu'il fait seul, ce qui approche, ce qui restera à toi."""
    n = config.AUTONOMY_THRESHOLD
    lines = ["🎓 **Où j'en suis, étape par étape**"]
    # Tri
    autos = state.keys_with_prefix("auto:")
    senders_auto = [a for a in autos if not a.startswith(("type:", "dossier:"))]
    lines.append(f"\n**Tri** : autonome pour {len(senders_auto)} expéditeur(s)"
                 + (f" ({', '.join(senders_auto[:5])}…)" if senders_auto else ""))
    rows = state.db.execute("SELECT DISTINCT sender FROM decisions WHERE auto = 0 ORDER BY ts DESC LIMIT 200").fetchall()
    close = []
    for r in rows:
        snd = r["sender"]
        if state.get(f"auto:{snd}"):
            continue
        ds = [d for d in state.decisions_for(snd, 50) if not d["auto"]]
        if not ds or ds[0]["action"] == "Répondre" or ds[0]["sensitive"]:
            continue
        streak = 0
        for d in ds:
            if d["action"] != ds[0]["action"] or d["sensitive"]:
                break
            streak += 1
        if 2 <= streak < n:
            close.append((streak, snd, ds[0]["action"]))
    for streak, snd, act in sorted(close, reverse=True)[:5]:
        lines.append(f"• {snd} → {act} : {streak}/{n}")
    folders_auto = [k.removeprefix("dossier:") for k in autos if k.startswith("dossier:")]
    if folders_auto:
        lines.append("• Je range seul dans : " + ", ".join(folders_auto))
    rows = state.db.execute("SELECT action, MAX(ts) AS t FROM decisions WHERE auto = 0 AND action LIKE 'Ranger dans %' "
                            "GROUP BY action ORDER BY t DESC LIMIT 100").fetchall()
    fclose = []
    for r in rows:
        f = r["action"].removeprefix("Ranger dans ")
        if f in folders_auto:
            continue
        k = folder_streak(state, f)
        if 1 <= k < FOLDER_STREAK:
            fclose.append((k, f))
    for k, f in sorted(fclose, reverse=True)[:5]:
        lines.append(f"• Dossier {f} : {k}/{FOLDER_STREAK} bons rangements d'affilée")
    kinds = [k.removeprefix("type:") for k in autos if k.startswith("type:")]
    if kinds:
        lines.append("• Par type : " + ", ".join(KIND_LABEL.get(k, k) for k in kinds))
    for kind in sorted(KIND_AUTONOMY):
        if state.get(f"auto:type:{kind}"):
            continue
        ds = [d for d in state.decisions_for_kind(kind, 50) if not d["auto"]]
        streak = 0
        for d in ds:
            if d["action"] != ds[0]["action"] or d["sensitive"]:
                break
            streak += 1
        if 2 <= streak < n:
            lines.append(f"• {KIND_LABEL[kind]} → {ds[0]['action']} : {streak}/{n}")
    # Brouillons
    quick = state.keys_with_prefix("quick:")
    lines.append(f"\n**Brouillons** : envoi en 1 clic pour {len(quick)} contact(s)")
    senders = state.db.execute("SELECT DISTINCT sender FROM drafts_log WHERE sent IS NOT NULL").fetchall()
    for r in senders[:30]:
        k = draft_streak(state, r["sender"])
        if 1 <= k < QUICK_SEND_STREAK and not state.get(f"quick:{r['sender']}"):
            lines.append(f"• {r['sender']} : {k}/{QUICK_SEND_STREAK} brouillons envoyés tels quels")
    # Agenda
    lines.append("\n**Agenda** : " + ("j'ajoute seul les rendez-vous détectés" if state.get("auto_cal")
                                       else f"{cal_streak(state)}/{CAL_STREAK} rendez-vous ajoutés d'affilée"))
    # Ce qui reste à toi
    lines.append("\n**Restera toujours à toi** : l'envoi des mails (ton choix), les invitations, "
                 "les mails sensibles, suspects ou de nouveaux expéditeurs.")
    return "\n".join(lines)
