"""Accès Gmail en code pur : détection des nouveaux mails, sans aucun modèle."""

import base64
import json
import threading
import zlib
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import config


class DraftChanged(Exception):
    """Le brouillon a été modifié entre l'aperçu et la confirmation : on ne l'envoie pas."""


class HistoryExpired(Exception):
    """L'historyId enregistré est trop ancien : Gmail ne le connaît plus."""


def _load_credentials(token_file: Path) -> Credentials:
    if not token_file.exists():
        raise SystemExit(f"Fichier d'autorisation introuvable : {token_file}. Lance autoriser.mjs sur ton PC.")
    creds = Credentials.from_authorized_user_file(str(token_file), config.SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        # On réécrit le fichier pour garder le jeton d'accès à jour (le refresh_token ne change pas).
        data = json.loads(token_file.read_text())
        data["token"] = creds.token
        data["expiry"] = creds.expiry.isoformat() + "Z" if creds.expiry else None
        token_file.write_text(json.dumps(data, indent=2))
    return creds


class Gmail:
    def __init__(self, token_file: Path = config.GMAIL_TOKEN_FILE):
        self.creds = _load_credentials(token_file)
        self._local = threading.local()

    @property
    def svc(self):
        """Un client Gmail par fil d'exécution : la connexion HTTPS de Google (httplib2) ne supporte pas
        d'être partagée entre deux actions simultanées (cause des SSLError)."""
        svc = getattr(self._local, "svc", None)
        if svc is None:
            svc = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
            self._local.svc = svc
        return svc

    def current_history_id(self) -> str:
        return str(self.svc.users().getProfile(userId="me").execute()["historyId"])

    def history_since(self, start_history_id: str, label: str = "INBOX") -> tuple[list[str], str]:
        """Identifiants des messages arrivés en boîte de réception depuis start_history_id.

        Renvoie (ids, nouvel_history_id). Lève HistoryExpired si Gmail ne connaît plus cet historyId.
        """
        ids: list[str] = []
        page_token = None
        latest = start_history_id
        while True:
            try:
                resp = (
                    self.svc.users()
                    .history()
                    .list(
                        userId="me",
                        startHistoryId=start_history_id,
                        historyTypes=["messageAdded"],
                        labelId=label,
                        pageToken=page_token,
                        maxResults=500,
                    )
                    .execute()
                )
            except HttpError as e:
                if e.resp.status == 404:
                    raise HistoryExpired() from e
                raise
            for h in resp.get("history", []):
                for added in h.get("messagesAdded", []):
                    mid = added["message"]["id"]
                    if mid not in ids:
                        ids.append(mid)
            latest = str(resp.get("historyId", latest))
            page_token = resp.get("nextPageToken")
            if not page_token:
                return ids, latest

    def fallback_unread(self) -> list[str]:
        """Repli si l'historyId a expiré : mails non lus des dernières 24 h en boîte de réception."""
        ids: list[str] = []
        page_token = None
        while True:
            resp = (
                self.svc.users()
                .messages()
                .list(userId="me", q="in:inbox is:unread newer_than:1d", pageToken=page_token, maxResults=100)
                .execute()
            )
            ids += [m["id"] for m in resp.get("messages", [])]
            page_token = resp.get("nextPageToken")
            if not page_token or len(ids) >= 200:
                return ids

    def get_message(self, message_id: str) -> dict:
        return self.svc.users().messages().get(userId="me", id=message_id, format="full").execute()


# --- Lecture d'un message (format "full" de l'API) ---

def header(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def body_parts(msg: dict) -> tuple[str, str]:
    """Renvoie (texte brut, html) en parcourant les parties MIME."""
    plain, html = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if part.get("filename"):
            return  # pièce jointe : jamais lue
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            html.append(_decode(data))
        for p in part.get("parts", []) or []:
            walk(p)

    walk(msg.get("payload", {}))
    return "\n".join(plain), "\n".join(html)


# --- Actions et historique (phase 2) ---
# Garde-fou : un seul envoi possible, send_draft(), déclenché uniquement par ta confirmation sur Discord.
# users.messages.send n'est jamais appelé.

import html as _html
import re
import time as _time
import unicodedata
from email.message import EmailMessage
from email import message_from_bytes as _message_from_bytes
from email import policy as _policy
from email.utils import getaddresses as _getaddresses
from email.utils import parseaddr as _parseaddr

SYSTEM_PREFIXES = ("CATEGORY_",)


def _norm(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


class GmailActions:
    """Actions limitées : libellés, corbeille, brouillons. Aucun envoi possible."""

    def __init__(self, gmail: "Gmail"):
        self.g = gmail
        self._labels: dict[str, str] = {}  # nom -> id
        self._labels_at = 0.0

    # libellés
    def labels(self) -> dict[str, str]:
        if _time.time() - self._labels_at > 600:
            res = self.g.svc.users().labels().list(userId="me").execute()
            self._labels = {l["name"]: l["id"] for l in res.get("labels", [])}
            self._labels_at = _time.time()
        return self._labels

    def user_folders(self) -> list[str]:
        """Dossiers de Victor (libellés personnels), sans ceux de l'agent. Liste gardée 10 minutes."""
        cached = getattr(self, "_folders", None)
        if cached is not None and _time.time() - getattr(self, "_folders_at", 0) < 600:
            return list(cached)
        res = self.g.svc.users().labels().list(userId="me").execute()
        out = []
        for l in res.get("labels", []):
            if l.get("type") == "user" and not l["name"].startswith("Agent"):
                out.append(l["name"])
        self._folders, self._folders_at = sorted(out), _time.time()
        return list(self._folders)

    def create_folder(self, name: str) -> str:
        """Crée le dossier (et sa catégorie parente si besoin) ; renvoie son nom exact."""
        parts = name.split("/")
        for k in range(1, len(parts) + 1):
            self.label_id("/".join(parts[:k]), create=True)
        self._folders = None
        return name

    def label_id(self, name: str, create: bool = False) -> str | None:
        lid = self.labels().get(name)
        if lid or not create:
            return lid
        created = self.g.svc.users().labels().create(userId="me", body={"name": name}).execute()
        self._labels[name] = created["id"]
        return created["id"]

    def modify(self, mid: str, add: list[str] = (), remove: list[str] = ()) -> None:
        self.g.svc.users().messages().modify(
            userId="me", id=mid, body={"addLabelIds": list(add), "removeLabelIds": list(remove)}
        ).execute()

    def keep_seen(self, mid: str) -> str:
        self.modify(mid, add=[self.label_id("Agent/Vu", create=True)], remove=["UNREAD"])
        return "marqué lu, gardé dans la boîte de réception"

    def trash(self, mid: str) -> str:
        self.modify(mid, remove=["UNREAD"])
        self.g.svc.users().messages().trash(userId="me", id=mid).execute()
        return "marqué lu, mis à la corbeille"

    def move(self, mid: str, folder: str) -> str:
        lid = self.label_id(folder)
        if not lid:
            raise ValueError(f"dossier introuvable : {folder}")
        self.modify(mid, add=[lid], remove=["INBOX", "UNREAD"])
        return f"rangé dans {folder}"

    def find_folders(self, query: str) -> list[str]:
        """Dossiers dont le nom contient la saisie (sans accents ni majuscules)."""
        q = _norm(query.strip())
        folders = self.user_folders()
        exact = [f for f in folders if _norm(f) == q or _norm(f.split("/")[-1]) == q]
        if exact:
            return exact
        return [f for f in folders if q and q in _norm(f)]

    # historique de l'expéditeur
    def sender_history(self, sender: str) -> dict:
        """Où vont d'habitude les mails de cet expéditeur (puis de son domaine)."""
        id_to_name = {v: k for k, v in self.labels().items()}

        def count_folders(q: str) -> dict[str, int]:
            res = self.g.svc.users().messages().list(userId="me", q=q, maxResults=20).execute()
            counts: dict[str, int] = {}
            for m in res.get("messages", []):
                meta = self.g.svc.users().messages().get(userId="me", id=m["id"], format="minimal").execute()
                for lid in meta.get("labelIds", []):
                    name = id_to_name.get(lid, "")
                    if lid.startswith("Label_") and name and not name.startswith("Agent"):
                        counts[name] = counts.get(name, 0) + 1
            return counts

        def estimate(q: str) -> int:
            res = self.g.svc.users().messages().list(userId="me", q=q, maxResults=1).execute()
            return int(res.get("resultSizeEstimate", 0))

        domain = sender.split("@")[-1]
        folders = count_folders(f"from:{sender} -in:inbox -in:trash -in:sent")
        scope = "expéditeur"
        if not folders and domain:
            folders = count_folders(f"from:@{domain} -in:inbox -in:trash -in:sent")
            scope = "domaine"
        return {
            "scope": scope,
            "folders": dict(sorted(folders.items(), key=lambda kv: -kv[1])[:5]),
            "trashed": estimate(f"from:{sender} in:trash"),
            "replied": estimate(f"in:sent to:{sender}"),
        }

    def register(self, to: str, name: str = "", limit: int = 10) -> tuple[str, list[str], int | None]:
        """Tu ou vous, d'après les mails que Victor a envoyés à cette personne (adresse, puis nom).

        Renvoie ("tu" | "vous", exemples, jours depuis son dernier mail à elle ou None). Sans indice : "vous".
        """
        from .prefilter import clean_body  # import local pour éviter un cycle

        ids: list[str] = []
        queries = [f"in:sent to:{to}"]
        clean_name = re.sub(r"[^\w\s\-]", "", name or "").strip()
        if clean_name and len(clean_name.split()) >= 2 and clean_name.lower() != to.lower():
            queries.append(f'in:sent to:"{clean_name}"')
        for q in queries:
            res = self.g.svc.users().messages().list(userId="me", q=q, maxResults=limit).execute()
            for m in res.get("messages", []):
                if m["id"] not in ids:
                    ids.append(m["id"])
            if len(ids) >= 5:
                break
        votes, samples, last_ms = [], [], 0
        for mid in ids[:limit]:
            full = self.g.get_message(mid)
            last_ms = max(last_ms, int(full.get("internalDate") or 0))
            text = clean_body(full, max_chars=1500)
            if len(samples) < 3:
                samples.append(text[:800])
            recipients = [a for a in (header(full, "To") + "," + header(full, "Cc")).split(",") if "@" in a]
            v = guess_register(text, several=len(recipients) > 1)
            if v:
                votes.append(v)
        last_days = int((_time.time() * 1000 - last_ms) / 86_400_000) if last_ms else None
        if not votes:
            return "vous", samples, last_days
        reg = ("tu" if votes.count("tu") > votes.count("vous") or
               (votes.count("tu") == votes.count("vous") and votes[0] == "tu") else "vous")
        return reg, samples, last_days

    def thread_of(self, mid: str) -> str | None:
        try:
            return self.g.svc.users().messages().get(userId="me", id=mid, format="minimal").execute().get("threadId")
        except HttpError:
            return None

    def replied_since(self, thread_id: str, after_ms: int) -> str | None:
        """Identifiant de ta réponse envoyée dans cette conversation après after_ms, sinon None (code pur)."""
        try:
            th = self.g.svc.users().threads().get(userId="me", id=thread_id, format="minimal").execute()
        except HttpError:
            return None
        for m in th.get("messages", []):
            if ("SENT" in m.get("labelIds", []) and "DRAFT" not in m.get("labelIds", [])
                    and int(m.get("internalDate") or 0) > after_ms):
                return m.get("id") or "?"
        return None

    def restore(self, mid: str, remove_folder: str | None = None) -> None:
        """Annule une action : remet le mail en boîte de réception, non lu (et le sort du dossier indiqué)."""
        try:
            self.g.svc.users().messages().untrash(userId="me", id=mid).execute()
        except HttpError:
            pass
        lid = self.label_id(remove_folder) if remove_folder else None
        self.modify(mid, add=["INBOX", "UNREAD"], remove=[lid] if lid else [])

    def thread_context(self, msg: dict, max_messages: int = 3) -> str:
        """Messages précédents de la même conversation Gmail (pour comprendre de quoi on parle)."""
        from .prefilter import clean_body

        try:
            th = self.g.svc.users().threads().get(userId="me", id=msg["threadId"], format="full").execute()
        except Exception:
            return ""
        earlier = [m for m in th.get("messages", []) if m["id"] != msg["id"]
                   and int(m.get("internalDate") or 0) <= int(msg.get("internalDate") or 1e18)]
        out = []
        for m in earlier[-max_messages:]:
            frm = header(m, "From")
            who = "Victor" if config.MY_EMAIL and config.MY_EMAIL in frm.lower() else (_parseaddr(frm)[0] or _parseaddr(frm)[1])
            out.append(f"{who} a écrit :\n{clean_body(m, max_chars=700)}")
        return "\n\n".join(out)

    # brouillons
    @staticmethod
    def other_recipients(original: dict) -> list[str]:
        """Les autres destinataires du mail (À et Cc), sans Victor ni l'expéditeur : la liste « répondre à tous »."""
        me = {config.MY_EMAIL, _parseaddr(header(original, "Delivered-To"))[1].lower()} - {""}
        sender = {_parseaddr(header(original, h))[1].lower() for h in ("From", "Reply-To")} - {""}
        out: list[str] = []
        for _, addr in _getaddresses([header(original, "To"), header(original, "Cc")]):
            a = addr.strip().lower()
            if a and "@" in a and a not in me and a not in sender and a not in out:
                out.append(a)
        return out

    def _raw_reply(self, original: dict, body: str, html_body: str | None = None, reply_all: bool = False) -> dict:
        reply_to = header(original, "Reply-To") or header(original, "From")
        to_addr = _parseaddr(reply_to)[1]
        if config.MY_EMAIL and to_addr.lower() == config.MY_EMAIL:
            # Relance d'un mail que Victor a lui-même envoyé : on écrit à ses destinataires d'origine.
            to_addr = header(original, "To")
        subject = header(original, "Subject") or ""
        if not subject.lower().startswith(("re:", "re :")):
            subject = "Re: " + subject
        msg_id = header(original, "Message-ID") or header(original, "Message-Id")
        refs = (header(original, "References") + " " + msg_id).strip()
        em = EmailMessage()
        em["To"] = to_addr
        others = self.other_recipients(original) if reply_all else []
        if others:
            em["Cc"] = ", ".join(others)
        em["Subject"] = subject
        if msg_id:
            em["In-Reply-To"] = msg_id
            em["References"] = refs
        em.set_content(body)
        if html_body:
            em.add_alternative(html_body, subtype="html")
        raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
        return {"message": {"raw": raw, "threadId": original.get("threadId")}}

    def create_draft(self, original: dict, body: str, html_body: str | None = None,
                     reply_all: bool = False) -> tuple[str, str]:
        d = self.g.svc.users().drafts().create(
            userId="me", body=self._raw_reply(original, body, html_body, reply_all)).execute()
        return d["id"], d["message"]["id"]

    def update_draft(self, draft_id: str, original: dict, body: str, html_body: str | None = None,
                     reply_all: bool = False) -> tuple[str, str]:
        try:
            d = self.g.svc.users().drafts().update(
                userId="me", id=draft_id, body=self._raw_reply(original, body, html_body, reply_all)).execute()
        except HttpError as e:
            if e.resp.status == 404:  # brouillon supprimé ou envoyé entre-temps : on en recrée un
                return self.create_draft(original, body, html_body, reply_all)
            raise
        return d["id"], d["message"]["id"]

    def draft_details(self, draft_id: str) -> dict:
        """Contenu exact du brouillon tel qu'il est maintenant dans Gmail (y compris tes modifications Outlook)."""
        d = self.g.svc.users().drafts().get(userId="me", id=draft_id, format="raw").execute()
        raw = base64.urlsafe_b64decode(d["message"]["raw"])
        em = _message_from_bytes(raw, policy=_policy.default)
        part = em.get_body(preferencelist=("plain",))
        if part is not None:
            text = part.get_content()
        else:
            from .prefilter import html_to_text
            hpart = em.get_body(preferencelist=("html",))
            text = html_to_text(hpart.get_content()) if hpart is not None else ""
        return {
            "id": d["id"], "to": str(em.get("To", "")), "cc": str(em.get("Cc", "")), "subject": str(em.get("Subject", "")),
            "text": text.strip(), "digest": zlib.crc32(raw) & 0x7FFFFFFF,
        }

    def send_draft(self, draft_id: str, expected_digest: int) -> dict:
        """SEUL point d'envoi du programme. Appelé uniquement après ta confirmation explicite sur Discord,
        et seulement si le brouillon n'a pas changé depuis que tu l'as vu (empreinte identique)."""
        current = self.draft_details(draft_id)
        if current["digest"] != expected_digest:
            raise DraftChanged(current)
        return self.g.svc.users().drafts().send(userId="me", body={"id": draft_id}).execute()

    def set_reply_all(self, draft_id: str, original: dict, reply_all: bool) -> tuple[str, str, list[str]]:
        """Change seulement les destinataires du brouillon existant (le texte, même modifié par Victor, est gardé)."""
        d = self.g.svc.users().drafts().get(userId="me", id=draft_id, format="raw").execute()
        em = _message_from_bytes(base64.urlsafe_b64decode(d["message"]["raw"]), policy=_policy.default)
        del em["Cc"]
        others = self.other_recipients(original) if reply_all else []
        if others:
            em["Cc"] = ", ".join(others)
        raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
        body = {"message": {"raw": raw, "threadId": original.get("threadId")}}
        d = self.g.svc.users().drafts().update(userId="me", id=draft_id, body=body).execute()
        return d["id"], d["message"]["id"], others


_VOUS = re.compile(r"(?<![\w])(vous|votre|vos|vôtre)(?![\w])", re.I)


def guess_register(text: str, several: bool = False) -> str | None:
    """« tu », « vous » ou None d'après le texte écrit par Victor. « vous » ne compte pas si le mail
    avait plusieurs destinataires (vous pluriel)."""
    tu = len(re.findall(r"(?<![\w])(tu|toi|ton|ta|tes|te|tien|tienne)(?![\w])|(?<![\w])t['’](?=\w)", text, re.I))
    vous = 0 if several else len(_VOUS.findall(text))
    if tu == 0 and vous == 0:
        return None
    return "tu" if tu >= vous else "vous"


def markup_to_plain(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*|\*(.+?)\*", lambda m: m.group(1) or m.group(2), text)


def text_to_html(text: str) -> str:
    """Texte brut → HTML (échappé, retours à la ligne)."""
    return "<br>".join(_html.escape(line) for line in text.split("\n"))


def markup_to_html(text: str) -> str:
    """Signature → HTML : **gras**, *italique*, retours à la ligne."""
    out = []
    for line in text.split("\n"):
        line = _html.escape(line)
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"\*(.+?)\*", r"<i>\1</i>", line)
        out.append(line)
    return "<br>".join(out)


def mail_link(mid: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{mid}"


def draft_link(draft_msg_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#drafts?compose={draft_msg_id}"


# --- Agenda (création seulement sur ton clic « Ajouter à l'agenda ») ---

def create_calendar_event(gmail: "Gmail", ev: dict, description: str, attendees: list[str] | None = None) -> str:
    """Crée l'événement dans ton agenda principal. Sans attendees : personne n'est prévenu.
    Avec attendees (uniquement après ton clic « Envoyer l'invitation ») : Google leur envoie l'invitation."""
    from datetime import datetime, timedelta

    tz = config.TIMEZONE
    if ev.get("all_day"):
        d = datetime.strptime(ev["start"], "%Y-%m-%d")
        start, end = {"date": d.strftime("%Y-%m-%d")}, {"date": (d + timedelta(days=1)).strftime("%Y-%m-%d")}
    else:
        s = datetime.strptime(ev["start"], "%Y-%m-%dT%H:%M")
        e = datetime.strptime(ev["end"], "%Y-%m-%dT%H:%M") if ev.get("end") else s + timedelta(hours=1)
        start = {"dateTime": s.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": tz}
        end = {"dateTime": e.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": tz}
    body = {"summary": ev["title"], "start": start, "end": end, "description": description}
    if ev.get("location"):
        body["location"] = ev["location"]
    if attendees:
        body["attendees"] = [{"email": a} for a in attendees]
    cal = build("calendar", "v3", credentials=gmail.creds, cache_discovery=False)
    created = cal.events().insert(calendarId="primary", body=body,
                                  sendUpdates="all" if attendees else "none").execute()
    return created.get("htmlLink", "")


# --- Relances : tes envois restés sans réponse ---

def unanswered_sent(gmail: "Gmail", min_days: int, max_days: int = 14, limit: int = 10) -> list[dict]:
    """Conversations où ton mail est le dernier message, envoyé il y a min_days à max_days jours. Code pur."""
    from .prefilter import NO_REPLY, clean_body

    res = gmail.svc.users().messages().list(
        userId="me", q=f"in:sent newer_than:{max_days}d older_than:{min_days}d", maxResults=40).execute()
    seen, out = set(), []
    for m in res.get("messages", []):
        tid = m.get("threadId")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        th = gmail.svc.users().threads().get(userId="me", id=tid, format="full").execute()
        msgs = [x for x in th.get("messages", []) if "DRAFT" not in x.get("labelIds", [])]
        if not msgs:
            continue
        last = msgs[-1]
        if "SENT" not in last.get("labelIds", []):
            continue  # quelqu'un a répondu après toi
        to = header(last, "To")
        to_addr = _parseaddr(to)[1].lower()
        if not to_addr or to_addr == config.MY_EMAIL or NO_REPLY.search(to_addr):
            continue
        days = int((_time.time() * 1000 - int(last.get("internalDate") or 0)) / 86_400_000)
        out.append({"thread_id": tid, "message_id": last["id"], "to": to, "subject": header(last, "Subject"),
                    "days": days, "body": clean_body(last, max_chars=600)})
        if len(out) >= limit:
            break
    return out


# --- Pièces jointes (noms au tri ; contenu téléchargé seulement sur ton clic) ---

def attachments(msg: dict) -> list[dict]:
    out: list[dict] = []

    def walk(part: dict) -> None:
        body = part.get("body", {})
        if part.get("filename") and body.get("attachmentId"):
            out.append({"name": part["filename"], "id": body["attachmentId"], "size": int(body.get("size") or 0),
                        "mime": part.get("mimeType", "")})
        for p in part.get("parts", []) or []:
            walk(p)

    walk(msg.get("payload", {}))
    return out


def get_attachment(gmail: "Gmail", mid: str, att_id: str) -> bytes:
    a = gmail.svc.users().messages().attachments().get(userId="me", messageId=mid, id=att_id).execute()
    return base64.urlsafe_b64decode(a["data"] + "==")


def human_size(n: int) -> str:
    return f"{n / 1_048_576:.1f} Mo" if n >= 1_048_576 else f"{max(1, n // 1024)} Ko"


# --- Invitations calendrier reçues (.ics) ---

def calendar_invite(gmail: "Gmail", msg: dict) -> dict | None:
    """Lit l'invitation .ics du mail (pièce jointe ou partie text/calendar). Aucun modèle."""
    from . import ics

    found: list[dict] = []

    def walk(part: dict) -> None:
        mime = (part.get("mimeType") or "").lower()
        name = (part.get("filename") or "").lower()
        if mime == "text/calendar" or name.endswith(".ics"):
            found.append(part)
        for p in part.get("parts", []) or []:
            walk(p)

    walk(msg.get("payload", {}))
    for part in found[:3]:
        body = part.get("body", {})
        try:
            if body.get("data"):
                raw = base64.urlsafe_b64decode(body["data"] + "==")
            elif body.get("attachmentId") and int(body.get("size") or 0) < 300_000:
                raw = get_attachment(gmail, msg["id"], body["attachmentId"])
            else:
                continue
            inv = ics.parse(raw.decode("utf-8", errors="replace"))
            if inv:
                return inv
        except Exception:
            continue
    return None


RSVP = {"accept": "accepted", "maybe": "tentative", "decline": "declined"}


def respond_invite(gmail: "Gmail", inv: dict, answer: str) -> tuple[str, str]:
    """Répond à une invitation dans Google Agenda. Renvoie (résultat, lien).

    - L'événement est déjà dans ton agenda (Gmail l'y ajoute en général tout seul) : ta réponse y est enregistrée
      et Google prévient l'organisateur.
    - Sinon : en cas d'acceptation, l'événement est importé dans ton agenda ; l'organisateur n'est pas prévenu
      automatiquement (le bot te le dit).
    """
    status = RSVP[answer]
    cal = build("calendar", "v3", credentials=gmail.creds, cache_discovery=False)
    items = cal.events().list(calendarId="primary", iCalUID=inv["uid"]).execute().get("items", [])
    me = config.MY_EMAIL
    if items:
        ev = items[0]
        attendees = ev.get("attendees", [])
        mine = [a for a in attendees if a.get("self") or (me and a.get("email", "").lower() == me)]
        if mine:
            mine[0]["responseStatus"] = status
        elif me:
            attendees.append({"email": me, "responseStatus": status})
        done = cal.events().patch(calendarId="primary", eventId=ev["id"], body={"attendees": attendees},
                                  sendUpdates="all").execute()
        return "updated", done.get("htmlLink", "")
    if answer == "decline":
        return "not_in_calendar", ""
    tz = config.TIMEZONE
    if inv["all_day"]:
        start, end = {"date": inv["start"]}, {"date": inv["end"]}
    else:
        start = {"dateTime": inv["start"] + ":00", "timeZone": tz}
        end = {"dateTime": inv["end"] + ":00", "timeZone": tz}
    body = {"iCalUID": inv["uid"], "summary": inv["title"], "start": start, "end": end,
            "organizer": {"email": inv["organizer_email"] or me, "displayName": inv["organizer"]},
            "attendees": [{"email": me, "responseStatus": status}] if me else []}
    if inv.get("location"):
        body["location"] = inv["location"]
    done = cal.events().import_(calendarId="primary", body=body).execute()
    return "imported", done.get("htmlLink", "")


# --- Archivage, désinscription, agenda du jour, ménage ---

def archive(gmail: "Gmail", mid: str) -> None:
    """Sort le mail de la boîte de réception (il reste dans « Tous les messages »)."""
    gmail.svc.users().messages().modify(userId="me", id=mid, body={"removeLabelIds": ["INBOX"]}).execute()


def unsubscribe_info(msg: dict) -> dict | None:
    """Lien de désinscription en un clic (RFC 8058) annoncé par l'expéditeur, sinon None."""
    lu = header(msg, "List-Unsubscribe")
    post = header(msg, "List-Unsubscribe-Post")
    urls = re.findall(r"<(https://[^>]+)>", lu or "")
    if urls and "one-click" in (post or "").lower():
        return {"url": urls[0][:800], "one_click": True}
    return None


def unsubscribe_one_click(url: str) -> int:
    """Désinscription en un clic : POST « List-Unsubscribe=One-Click » sur l'adresse fournie par l'expéditeur.
    Appelé uniquement après ton clic. Ne suit aucun lien du corps du mail."""
    import ipaddress
    import socket
    import urllib.parse
    import urllib.request

    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("lien de désinscription invalide")
    for info in socket.getaddrinfo(u.hostname, 443):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError("adresse de désinscription non publique")
    req = urllib.request.Request(url, data=b"List-Unsubscribe=One-Click", method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "User-Agent": "AgentMail/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status


def agenda_today(gmail: "Gmail", days: int = 1) -> list[dict]:
    """Événements de ton agenda principal pour aujourd'hui (ou les N prochains jours)."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(config.TIMEZONE)
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)
    cal = build("calendar", "v3", credentials=gmail.creds, cache_discovery=False)
    items = cal.events().list(calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),
                              singleEvents=True, orderBy="startTime", maxResults=20).execute().get("items", [])
    out = []
    for e in items:
        if e.get("status") == "cancelled":
            continue
        mine = [a for a in e.get("attendees", []) if a.get("self")]
        if mine and mine[0].get("responseStatus") == "declined":
            continue
        s = e.get("start", {})
        out.append({"title": e.get("summary") or "(sans titre)",
                    "start": s.get("dateTime") or s.get("date"), "all_day": "date" in s,
                    "location": e.get("location")})
    return out


def inbox_older(gmail: "Gmail", days: int = 14, limit: int = 30) -> list[dict]:
    """Mails restés dans la boîte de réception depuis plus de N jours."""
    res = gmail.svc.users().messages().list(userId="me", q=f"in:inbox older_than:{days}d", maxResults=limit).execute()
    out = []
    for m in res.get("messages", []):
        full = gmail.svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                                metadataHeaders=["From", "Subject"]).execute()
        out.append({"mid": m["id"], "from": _parseaddr(header(full, "From"))[0] or _parseaddr(header(full, "From"))[1],
                    "subject": header(full, "Subject") or "(sans objet)"})
    return out
