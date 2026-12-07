import asyncio, base64, sys, tempfile, types, csv, time, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mail import config
config.DATA_DIR = Path(tempfile.mkdtemp())
config.MY_EMAIL = "moi@exemple.fr"; config.OWNER_USER_ID = 42; config.DISCORD_CHANNEL_ID = 100
config.SIGNATURE = "Victor"; config.FAMILY_EMAILS = ["papa@famille.fr"]
config.ALWAYS_KEEP_SENDERS = ["accounts.google.com"]; config.ALWAYS_KEEP_SUBJECT_WORDS = ["billet"]
from mail import llm, pipeline, prefilter, gmail_client
llm.COSTS_FILE = config.DATA_DIR / "costs.csv"
from mail.state import State

def enc(s): return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")
def msg(mid, frm, subject="Rdv", labels=("INBOX","CATEGORY_PERSONAL"), body="Bonjour, dispo jeudi ?"):
    return {"id": mid, "threadId": "t"+mid, "labelIds": list(labels), "payload": {"headers": [
        {"name":"From","value":frm},{"name":"Subject","value":subject},{"name":"Message-ID","value":f"<{mid}@ex>"}],
        "parts":[{"mimeType":"text/plain","body":{"data":enc(body)}}]}}

# --- always keep ---
assert prefilter.is_ignorable(msg("a","no-reply@accounts.google.com",labels=("INBOX","CATEGORY_UPDATES")), config.MY_EMAIL)[0] is False
assert prefilter.is_ignorable(msg("b","noreply@sncf.example","Votre billet",labels=("INBOX","CATEGORY_UPDATES")), config.MY_EMAIL)[0] is False
assert prefilter.is_ignorable(msg("c","noreply@sncf.example","Promo",labels=("INBOX","CATEGORY_UPDATES")), config.MY_EMAIL)[0] is True
print("always_keep OK")

# --- validate_triage ---
opts = ["Garder","Corbeille","Répondre","Ranger dans Voyages","Pas de conseil"]
v = llm.validate_triage({"state":"action","advice":"Corbeille","needs_reply":True}, opts); assert v["advice"]=="Garder"
v = llm.validate_triage({"state":"suspect","advice":"Répondre","needs_reply":True}, opts); assert v["advice"]=="Corbeille" and not v["needs_reply"]
v = llm.validate_triage({"state":"info","advice":"Ranger dans Inventé"}, opts); assert v["advice"]=="Pas de conseil"
v = llm.validate_triage({"state":"info","advice":"Répondre","needs_reply":False}, opts); assert v["advice"]=="Garder"
fl = ["Voyages","Finances/Assurance","Documents Utiles"]
v = llm.validate_triage({"state":"info","advice":"Garder","folders":["Finances/Assurance","Inventé","Voyages","Documents Utiles"]}, opts, fl)
assert v["folders"]==["Finances/Assurance","Voyages","Documents Utiles"] and v["new_folder"] is None, v
v = llm.validate_triage({"state":"info","advice":"Garder","folders":[],"new_folder":" Documents Utiles / Voiture "}, opts, fl)
assert v["new_folder"]=="Documents Utiles/Voiture", v
v = llm.validate_triage({"state":"info","advice":"Garder","folders":["Voyages"],"new_folder":"X"}, opts, fl); assert v["new_folder"] is None
assert llm.clean_folder_name("Agent/Truc") is None and llm.clean_folder_name("null") is None and llm.clean_folder_name("a"*61) is None
print("dossiers proposés OK")
v = llm.validate_triage({"state":"bizarre","advice":"Corbeille","sensitive":True}, opts); assert v["state"]=="info" and v["advice"]=="Garder"
print("validate_triage OK")

# --- fake Claude ---
class FakeResp:
    def __init__(self, text, tin=1000, tout=200):
        self.content=[types.SimpleNamespace(type="thinking", text="xx"), types.SimpleNamespace(type="text", text=text)]
        self.usage=types.SimpleNamespace(input_tokens=tin, output_tokens=tout, cache_creation_input_tokens=0, cache_read_input_tokens=0)
calls=[]
class FakeClient:
    class messages:
        @staticmethod
        def create(**kw):
            calls.append(kw)
            if kw["model"]==config.MODEL_TRIAGE:
                return FakeResp('Voici: {"state":"action","needs_reply":true,"priority":"haute","reason":"rdv","summary":"Jean demande jeudi.","sensitive":false,"advice":"Répondre","advice_reason":"il attend","reply_hint":"Répondre avant jeudi","quick_replies":["Oui, jeudi me va","Non, pas dispo","**Oui** <b>"]}')
            return FakeResp('{"tu": false, "body": "Bonjour Jean,\\n\\nJeudi me va.\\n\\nBonne journée,"}', 2000, 300)
llm._client = FakeClient()

# --- fake Gmail ---
class Exec:
    def __init__(self, v): self.v=v
    def execute(self): return self.v
class FakeSvc:
    def __init__(self, store): self.s=store; self.log=[]
    def users(self): return self
    def messages(self): return self
    def drafts(self): return self
    def labels(self): return self
    def threads(self): return self
    def attachments(self): return self
    def list(self, userId, q=None, maxResults=None, **k):
        if q is None: return Exec({"labels":[{"id":"Label_1","name":"Voyages","type":"user"},{"id":"Label_16","name":"Agent/Vu","type":"user"},{"id":"Label_2","name":"Etudes/Master","type":"user"}]})
        if "-in:inbox" in q and "from:jean" in q: return Exec({"messages":[{"id":"h1"},{"id":"h2"}]})
        if q.startswith("in:sent") and "marc" in q.lower(): return Exec({"messages":[{"id":"s1"},{"id":"s2"},{"id":"s3"}]})
        return Exec({"messages":[], "resultSizeEstimate":0})
    def get(self, userId, id=None, format=None, messageId=None):
        if messageId is not None:
            return Exec({"data": base64.urlsafe_b64encode(ATTACH.get(id, b"%PDF-1.4 test")).decode()})
        if id in ("h1","h2"): return Exec({"labelIds":["Label_1"]})
        if id.startswith("t"): return Exec(THREADS.get(id, {"messages": []}))
        if id.startswith("d") and format=="raw": return Exec({"id":id,"message":{"id":"dmx","raw":self.last_raw}})
        return Exec(self.s[id])
    def create(self, userId, body):
        if "name" in body: self.log.append(("label.create", body)); return Exec({"id":"Label_99"})
        self.log.append(("draft.create", body)); self.last_raw=body["message"]["raw"]; return Exec({"id":"d1","message":{"id":"dm1"}})
    def update(self, userId, id, body):
        self.log.append(("draft.update", id, body)); self.last_raw=body["message"]["raw"]; return Exec({"id":id,"message":{"id":"dm2"}})
    def modify(self, userId, id, body): self.log.append(("modify", id, body)); return Exec({})
    def trash(self, userId, id): self.log.append(("trash", id)); return Exec({})
    def untrash(self, userId, id): self.log.append(("untrash", id)); return Exec({})
    def send(self, userId=None, body=None, **k):
        assert body and set(body)=={"id"}, "seul drafts.send(id) est autorisé"
        self.log.append(("draft.send", body["id"])); return Exec({"id":"sent1"})

THREADS = {}
ATTACH = {}
SENT_IDS = []
store = {"m1": msg("m1","Jean <jean@ex.fr>"), "m2": msg("m2","promo@ex.fr",labels=("INBOX","CATEGORY_PROMOTIONS"))}
class FakeGmail:
    def __init__(self): self.svc = FakeSvc(store); self.creds = None
    def get_message(self, mid): return store[mid]
    def fallback_unread(self): return []
    def current_history_id(self): return "100"
    def history_since(self, start, label="INBOX"): return (SENT_IDS if label=="SENT" else []), "101"
g = FakeGmail(); acts = gmail_client.GmailActions(g)
st = State(config.DATA_DIR/"s.db")

post = pipeline.process(g, acts, st, "m1", dry_run=False)
assert post["advice"]=="Répondre" and post["draft_id"]=="d1" and post["folders"]==["Voyages"] and post["tu"] is False, post
kind, body = g.svc.log[0]; raw = base64.urlsafe_b64decode(body["message"]["raw"]).decode()
assert "To: jean@ex.fr" in raw and "Subject: Re: Rdv" in raw and "In-Reply-To: <m1@ex>" in raw and "Jeudi me va" in raw and "Victor" in raw and "text/html" in raw, raw
assert body["message"]["threadId"]=="tm1"
nc = len(calls); lot_item = pipeline.process(g, acts, st, "m2", dry_run=False)
assert lot_item["lot"] and lot_item["advice"]=="Corbeille" and lot_item["reason"]=="catégorie Promotions", lot_item
assert len(calls)==nc and not [l for l in g.svc.log if l[0] in ("trash","modify")], "pub : aucun modèle, rien déplacé sans Victor"
assert "<email>" in calls[0]["messages"][0]["content"] and "tools" not in calls[0]
rows = list(csv.DictReader(open(llm.COSTS_FILE)))
assert len(rows)==2 and abs(float(rows[0]["cost_usd"]) - (1000/1e6*0.10+200/1e6*0.50))<1e-9
print("pipeline + coûts OK, dépensé", llm.spent_today())
# notification (catégorie Mises à jour, no-reply) : plus écartée, triée comme un mail normal
store["mu"]=msg("mu","noreply@banque.example","Votre relevé",labels=("INBOX","CATEGORY_UPDATES"))
pu = pipeline.process(g, acts, st, "mu", dry_run=False); assert pu and not pu.get("lot") and len(calls)>nc, pu
store["mme"]=msg("mme","moi@exemple.fr","Note",labels=("INBOX",)); assert pipeline.process(g, acts, st, "mme", dry_run=False) is None
# trié « sans intérêt » (inutile + Corbeille, pas sensible) : rejoint aussi le lot ; jamais s'il est sensible
real_tri0 = llm.triage
def tri_useless(sens):
    def f(*a, **kw):
        r = real_tri0(*a, **kw); r.update(state="inutile", advice="Corbeille", needs_reply=False, sensitive=sens); return r
    return f
llm.triage = tri_useless(False); store["mi"]=msg("mi","Notif <notif@app.example>","Nouveauté")
pi = pipeline.process(g, acts, st, "mi", dry_run=False); assert pi["lot"] and pi["reason"]=="jugé sans intérêt", pi
st.db.execute("DELETE FROM processed WHERE message_id='mi'"); st.db.commit()
assert not pipeline.process(g, acts, st, "mi", dry_run=False, force=True).get("lot"), "sorti du lot : carte normale"
llm.triage = tri_useless(True); store["mj"]=msg("mj","Notif <notif@app.example>","Sécurité")
assert not pipeline.process(g, acts, st, "mj", dry_run=False).get("lot"), "sensible : jamais dans le lot"
llm.triage = real_tri0
print("lot : pubs et mails sans intérêt OK")

# budget
config.DAILY_BUDGET_USD = 0.0
store["m3"]=msg("m3","Jean <jean@ex.fr>")
p3 = pipeline.process(g, acts, st, "m3", dry_run=False)
assert "Budget" in p3["summary"] and p3["draft_id"] is None
config.DAILY_BUDGET_USD = 2.0
print("budget OK")

# décisions prises dans la même seconde : la plus récente d'abord
from mail import learn
st_t = State(config.DATA_DIR/"tie.db")
_t = time.time; time.time = lambda: 1_000_000
st_t.record_decision(1, "x@ex.fr", "", "Ranger dans A", "info", False)
st_t.record_decision(2, "x@ex.fr", "", "Ranger dans B", "info", False)
time.time = _t
assert learn.past_folders(st_t, "x@ex.fr")==["B","A"], learn.past_folders(st_t, "x@ex.fr")
print("ordre des décisions OK")

# actions
assert acts.find_folders("master")==["Etudes/Master"] and acts.find_folders("voyages")==["Voyages"]
acts.move("m1","Voyages"); acts.trash("m1"); acts.keep_seen("m1")
mods=[l for l in g.svc.log if l[0] in ("modify","trash")]
assert mods[0][2]=={"addLabelIds":["Label_1"],"removeLabelIds":["INBOX","UNREAD"]}
assert ("trash","m1") in mods
assert mods[-1][2]=={"addLabelIds":["Label_16"],"removeLabelIds":["UNREAD"]}
import inspect
src = inspect.getsource(gmail_client)
assert src.count(".send(")==1 and "drafts().send(" in src and "messages().send" not in src
# tutoiement d'après l'historique + contexte transféré
store["s1"]=msg("s1","moi@exemple.fr",body="Salut Marc, tu as vu la candidature de Paul ? Je t'envoie son CV.")
store["s2"]=msg("s2","moi@exemple.fr",body="Merci, je te tiens au courant.")
store["s3"]=msg("s3","moi@exemple.fr",body="Bonne journée à vous tous !")
for k in ("s1","s2","s3"): store[k]["payload"]["headers"].append({"name":"To","value":"marc@ex.fr"})
reg, samples, last = acts.register("marc@ex.fr", "Marc Durand"); assert reg=="tu" and samples and last is None, (reg, samples)
assert acts.register("inconnu@ex.fr", "")[0]=="vous"
fwd = msg("m9","Marc Durand <marc@ex.fr>","TR: Recherche d'alternance",
          body="Paul D a finalement opté pour un autre apprentissage.\n\nMarc\n\n---------- Forwarded message ---------\nDe : Paul D <paul@ex.fr>\nObjet : Recherche d'alternance\n\nBonjour, je cherche une alternance en data.")
store["m9"]=fwd
assert prefilter.clean_body(fwd).startswith("Paul D a finalement") and "je cherche une alternance" in prefilter.quoted_context(fwd)
n0=len(calls); pipeline.process(g, acts, st, "m9", dry_run=False)
draft_call=[c for c in calls[n0:] if c["model"]==config.MODEL_DRAFT][0]["messages"][0]["content"]
assert "Registre : tutoiement" in draft_call and "je cherche une alternance" in draft_call and "Formule de nouvelles : non" in draft_call, draft_call
# texte réel (Outlook) : la partie transférée doit être trouvée
real = "Paul D a finalement opté pour un autre apprentissage.\n\nMarc Durand\n\nDirecteur\n\nDe : Alex SMITH <alex@ex.fr>\nEnvoyé : mardi 24 novembre 2026 13:57\nObjet : RE: Recherche d'alternance\n\nHello Marc,\nPaul has pulled out of the process as he has another Apprenticeship offer."
rm = msg("m10","Marc Durand <marc@ex.fr>","TR: Recherche d'alternance",body=real)
assert "Paul has pulled out" in prefilter.quoted_context(rm) and "pulled" not in prefilter.clean_body(rm)
# « refais » : pas d'ancien brouillon transmis
store["m10"]=rm; pp=pipeline.process(g, acts, st, "m10", dry_run=False)
n0=len(calls); pipeline.rewrite_draft(g, acts, {**pp, "n":99}, "refais")
dc=calls[-1]["messages"][0]["content"]; assert "brouillon_precedent" not in dc and "Consigne" not in dc, dc
config.GREETINGS=[("Marc Durand","Salut Papa")]
store["m12"]=msg("m12","Marc Durand <marc@ex.fr>","Photos"); n0=len(calls)
pp=pipeline.process(g, acts, st, "m12", dry_run=False)
dc=[c for c in calls[n0:] if c["model"]==config.MODEL_DRAFT][0]["messages"][0]["content"]
assert "Ouverture imposée : « Salut Papa, »" in dc and "Famille : oui" in dc, dc
raw=base64.urlsafe_b64decode(g.svc.log[-1][1]["message"]["raw"]).decode() if g.svc.log[-1][0]=="draft.create" else ""
assert raw and "Victor\n" not in raw.split("Content-Type: text/html")[0][-20:], "pas de signature pour la famille"
config.GREETINGS=[]
# répondre à un / à tous
ra = msg("m14","Jean <jean@ex.fr>","Réunion")
ra["payload"]["headers"] += [{"name":"To","value":"Moi <moi@exemple.fr>, Paul <paul@ex.fr>"},{"name":"Cc","value":"lea@ex.fr, jean@ex.fr"}]
assert gmail_client.GmailActions.other_recipients(ra)==["paul@ex.fr","lea@ex.fr"], gmail_client.GmailActions.other_recipients(ra)
store["m14"]=ra; pp=pipeline.process(g, acts, st, "m14", dry_run=False)
assert pp["others"]==["paul@ex.fr","lea@ex.fr"]
raw0=base64.urlsafe_b64decode(g.svc.last_raw).decode(); assert "Cc:" not in raw0
did, dmid, others = acts.set_reply_all("d1", ra, True)
raw1=base64.urlsafe_b64decode(g.svc.last_raw).decode()
assert "Cc: paul@ex.fr, lea@ex.fr" in raw1 and "Jeudi me va" in raw1 and "To: jean@ex.fr" in raw1, raw1
acts.set_reply_all("d1", ra, False); assert "Cc:" not in base64.urlsafe_b64decode(g.svc.last_raw).decode()
print("répondre à un / à tous OK")
print("tutoiement + contexte OK")
print("actions OK (aucun envoi)")

# --- bot ---
from mail import bot as botmod
botmod.Gmail = lambda: g
botmod.GmailActions = lambda _g: acts
class FakeHead:
    def __init__(self, i, t, view): self.id=i; self.content=t; self.view=view; self.edits=[]
    async def edit(self, content=None, view="keep"):
        if content is not None: self.content=content
        if view!="keep": self.view=view
        self.edits.append((content, view))
class FakeThread:
    archived=False
    def __init__(self): self.sent=[]; self.edits=[]; self.heads={}
    def get_partial_message(self, i): return self.heads[i]
    async def add_user(self, u): self.members=getattr(self,"members",[])+[u.id]
    async def edit(self, **k): self.edits.append(k); self.archived=k.get("archived", self.archived)
    async def delete(self): self.deleted=True
    async def send(self, text, allowed_mentions=None, view=None):
        self.sent.append(text); self.views=getattr(self,'views',[])+[view]
        h=FakeHead(9000+len(self.sent)+id(self)%1000*100, text, view); self.heads[h.id]=h; return h
def shown(content, embed):
    """Texte visible d'un message : le texte au-dessus + le cadre (auteur, titre, corps)."""
    parts=[content or ""]
    if embed is not None:
        parts += [getattr(embed.author,"name",None) or "", embed.title or "", embed.description or ""]
    return "\n".join(x for x in parts if x)
class FakeMsg:
    def __init__(self, id, content, embed=None): self.id=id; self.embed=embed; self.text=content; self.content=shown(content, embed); self.thread=None; self.edits=[]
    async def edit(self, content='keep', view='keep', embed='keep'):
        if content!='keep': self.text=content
        if embed!='keep': self.embed=embed
        self.content=shown(self.text, self.embed); self.edits.append(self.content)
        if view!='keep': self.view=view
    async def create_thread(self, name, auto_archive_duration): self.thread=FakeThread(); return self.thread
class FakeChannel:
    id=100
    guild=types.SimpleNamespace(id=1)
    def __init__(self): self.msgs={}; self.sent=[]; self.n=1000; self.threads={}
    async def create_thread(self, name, type=None, auto_archive_duration=None):
        t=FakeThread(); t.id=70000+len(self.threads); t.name=name; t.members=[]; t.parent_id=self.id; self.threads[t.id]=t; return t
    async def send(self, text=None, **k):
        self.n+=1; m=FakeMsg(self.n, text, k.get('embed')); m.view=k.get('view'); self.msgs[self.n]=m; self.sent.append(m.content); return m
    async def fetch_message(self, id):
        if id not in self.msgs: raise botmod.discord.NotFound(types.SimpleNamespace(status=404, reason="nf"), "x")
        return self.msgs[id]
    @property
    def last_message_id(self): return max(self.msgs) if self.msgs else None
    def get_partial_message(self, i):
        ch=self
        class P:
            async def delete(s): ch.msgs.pop(i, None)
        return P()

def ids_of(view):
    out=[]
    for c in (view.children if view else []):
        cid=getattr(c,"custom_id",None)
        if cid and cid.startswith("am:menu:"):
            n=cid.split(":")[2]; out += [f"am:{o.value}:{n}" for o in c.item.options]
        elif cid: out.append(cid)
    return out

def lot_open_n(lot):
    return len(botmod.lot_open_items(lot))

def head_of(b, m, n):
    return m.thread.heads[int(b.state.get(f"thead:{n}"))]

async def scenario():
    st2 = State(config.DATA_DIR/"bot.db")
    b = botmod.AgentMailBot(st2)
    ch = FakeChannel(); b.channel = lambda: ch
    botmod.discord.Thread = FakeThread  # isinstance(th, discord.Thread) dans close_thread
    b.get_channel = lambda i: ch.threads.get(i) or (ch.msgs[i].thread if i in ch.msgs and ch.msgs[i].thread else None)
    class Svc:  # messages de service d'un type, postés dans le salon (plus de fils de service)
        def __init__(self, key): self.key=key; self.members=[42]
        def ids(self): return [int(m["id"]) for m in json.loads(b.state.get("svc_msgs") or "[]") if m["key"]==self.key and int(m["id"]) in ch.msgs]
        @property
        def sent(self): return [ch.msgs[i].content for i in self.ids()]
        @property
        def views(self): return [ch.msgs[i].view for i in self.ids()]
        @property
        def msgs(self): return [ch.msgs[i] for i in self.ids()]
        @property
        def heads(self): return {i: ch.msgs[i] for i in self.ids()}
        async def send(self, text, **k): return await ch.send(text, **k)
    def svc(key): return Svc(key)
    async def fetch_channel(i): raise botmod.discord.NotFound(types.SimpleNamespace(status=404, reason="nf"), "x")
    b.fetch_channel = fetch_channel
    store["m4"]=msg("m4","Jean <jean@ex.fr>","Dîner")
    store["m5"]=msg("m5","Jean <jean@ex.fr>","Photos")
    st2.set_history_id("1")
    async def nb(*a): return ["m4","m5"]
    pipeline_next = pipeline.next_batch
    botmod.pipeline.next_batch = lambda gm, s: ["m4","m5"]
    await b.poll_once()
    assert len(ch.sent)==2 and "#1" in ch.sent[0] and "Je propose : répondre" in ch.sent[0] and "[VOUS]" in ch.sent[0], ch.sent[0]
    # carte unique : pas de fil ouvert d'office ; ✅ sur la proposition (Répondre) en premier
    m1=ch.msgs[int(st2.post_by_number(1)["discord_id"])]
    assert m1.thread is None, "pas de fil d'office"
    ids1=[c.custom_id for c in m1.view.children]
    assert ids1[:4]==["am:send:1","am:edit:1","am:redo:1","am:instr:1"], ids1
    assert "am:qr:1:0" in ids1 and "am:qr:1:1" in ids1 and "am:keep:1" in ids1 and "am:trash:1" in ids1, ids1
    assert [c.item.label for c in m1.view.children if c.custom_id.startswith("am:qr:")][-1]=="Oui b", "réponses rapides nettoyées par le code"
    assert "✏️ **Brouillon**" in m1.content and "> Jeudi me va." in m1.content, "brouillon affiché sur la carte"
    print(ch.sent[0]); print("---")
    p1 = st2.post_by_number(1)
    # réaction d'un autre utilisateur : ignorée
    ev = types.SimpleNamespace(user_id=7, channel_id=100, message_id=int(p1["discord_id"]), emoji="🗑️")
    await b.on_raw_reaction_add(ev); assert st2.post_by_number(1)["status"]=="pending"
    # 🗑️ de Victor
    ev.user_id=42; await b.on_raw_reaction_add(ev)
    m1=ch.msgs[int(p1["discord_id"])]
    assert st2.post_by_number(1)["status"]=="done" and "corbeille" in m1.content
    assert m1.content.startswith("✅ **#1 ·") and "\n" not in m1.content and m1.view is None, m1.content  # carte réduite
    # réaction en double : ignorée
    n_before=len(g.svc.log); await b.on_raw_reaction_add(ev); assert len(g.svc.log)==n_before
    # 📨 puis réponse « 1 »
    p2 = st2.post_by_number(2)
    await b.on_raw_reaction_add(types.SimpleNamespace(user_id=42, channel_id=100, message_id=int(p2["discord_id"]), emoji="📨"))
    m2 = ch.msgs[int(p2["discord_id"])]; assert m2.thread and "<@42>" in m2.thread.sent[-1] and "Voyages" in [getattr(c.item,"label",None) for c in m2.thread.views[-1].children]
    th = types.SimpleNamespace(id=int(p2["discord_id"]), parent_id=100)
    class T(botmod.discord.Thread): pass
    fake_msg = types.SimpleNamespace(author=types.SimpleNamespace(id=42, bot=False), content="1", channel=th)
    botmod.discord.Thread  # isinstance check needs real Thread; call handler directly
    await b.on_thread_message(st2.post_by_number(2), "1")
    assert st2.post_by_number(2)["status"]=="done" and "Voyages" in m2.content and "<@42>" not in m2.thread.sent[-1]
    # ✏️ consigne sur un nouveau mail
    store["m6"]=msg("m6","Jean <jean@ex.fr>","Projet")
    botmod.pipeline.next_batch = lambda gm, s: ["m6"]
    await b.poll_once(); p3 = st2.post_by_number(3)
    await b.on_thread_message(p3, "Dis que je suis pris jeudi, propose vendredi")
    assert any("Projet" in str(c) or "vendredi" in c["messages"][0]["content"] for c in calls[-1:])
    assert "Consigne de Victor" in calls[-1]["messages"][0]["content"]
    # ok tout
    store["m7"]=msg("m7","Jean <jean@ex.fr>","Info")
    botmod.pipeline.next_batch = lambda gm, s: ["m7"]
    await b.poll_once()
    cmd = types.SimpleNamespace(content="ok tout sauf 3", author=types.SimpleNamespace(id=42,bot=False))
    await b.on_command(cmd)
    assert st2.post_by_number(4)["status"]=="done" and st2.post_by_number(3)["status"]!="done", ch.sent[-1]
    print(ch.sent[-1])
    await b.on_command(types.SimpleNamespace(content="déplace le 3 dans master"))
    assert st2.post_by_number(3)["status"]=="done" and "Master" in ch.sent[-1]
    print(ch.sent[-1])
    # boutons
    store["m8"]=msg("m8","Jean <jean@ex.fr>","Facture")
    botmod.pipeline.next_batch = lambda gm, s: ["m8"]
    await b.poll_once(); p5 = st2.post_by_number(5); m5 = ch.msgs[int(p5["discord_id"])]
    ids = ids_of(m5.view)  # tout est sur la carte du salon
    assert "am:keep:5" in ids and "am:trash:5" in ids and "am:full:5" in ids and "am:blk:5" in ids, ids
    assert "am:f:5:0" in ids and "af:cat:5" in ids and "am:send:5" in ids, ids
    rows=[c.item.row for c in m5.view.children]; assert rows==sorted(rows) and max(rows)<=4, rows
    # « Ranger dans X » proposé : bouton ✅ Ranger en premier, X pas en double dans les dossiers
    v=botmod.card_view(5, {"advice":"Ranger dans Etudes/Master","folders":["Etudes/Master","Voyages"]}, ["Voyages"])
    cids=[c.custom_id for c in v.children]
    assert cids[0]=="am:advice:5" and "Master" in v.children[0].item.label and "am:f:5:0" not in cids and "am:f:5:1" in cids, cids
    v=botmod.card_view(5, {"advice":"Répondre","status":"replied"}, [])
    assert not any(":draft:" in c.custom_id for c in v.children), "plus de Répondre une fois répondu"
    class Resp:
        def __init__(self): self.msgs=[]; self.deferred=False
        async def send_message(self, t, ephemeral=False): self.msgs.append(t)
        async def defer(self): self.deferred=True
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=Resp())
    await b.on_button(intr, "keep", 5, None); assert st2.post_by_number(5)["status"]=="pending" and intr.response.msgs
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp())
    await b.on_button(intr, "folder", 5, None)
    assert intr.response.deferred and m5.thread and m5.thread.views[-1] is not None
    fids = [c.custom_id for c in m5.thread.views[-1].children]; assert fids[0]=="am:f:5:0", fids
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp())
    await b.on_button(intr, "f", 5, 0)
    f0=st2.post_by_number(5)["folders"][0]
    assert st2.post_by_number(5)["status"]=="done" and m5.view is None and f0 in m5.content, m5.content
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp())
    await b.on_button(intr, "trash", 5, None); assert "déjà traité" in intr.response.msgs[0]
    print("boutons OK")
    # menu « Autre dossier » (catégorie puis sous-dossier) + création de dossier
    from mail.bot import folder_tree, folders_view
    tree = folder_tree(["Etudes/Master","Voyages","Etudes","Etudes/Licence","Notes"])
    assert tree == {"Etudes":["Etudes","Etudes/Licence","Etudes/Master"],"Notes":["Notes"],"Voyages":["Voyages"]}, tree
    vv = folders_view(9, ["Voyages"], ["Voyages","Etudes/Master"], "Documents Utiles/Voiture")
    cids = [c.custom_id for c in vv.children]; assert cids == ["am:f:9:0","am:nf:9","af:cat:9"], cids
    from mail.bot import ActionButton, FolderSelect, MenuSelect
    import re as _re
    assert not _re.fullmatch(ActionButton.__discord_ui_compiled_template__, "af:cat:9") if hasattr(ActionButton,"__discord_ui_compiled_template__") else True
    for mid in ("mf1","mf2","mf3"):
        store[mid]=msg(mid,"Jean <jean@ex.fr>","Contrôle technique "+mid)
    botmod.pipeline.next_batch = lambda gm, s: ["mf1","mf2","mf3"]
    await b.poll_once()
    nums = [st2.db.execute("SELECT n FROM posts WHERE gmail_id=?", (m,)).fetchone()[0] for m in ("mf1","mf2","mf3")]
    pA, pB, pC = [st2.post_by_number(x) for x in nums]
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9001)
    await b.on_button(intr, "folder", pA["n"], None)
    mA = ch.msgs[int(pA["discord_id"])]
    ids = [c.custom_id for c in mA.thread.views[-1].children]
    assert f"af:cat:{pA['n']}" in ids and "créer" in mA.thread.sent[-1], (ids, mA.thread.sent[-1])
    class FUpV:
        def __init__(self): self.msgs=[]; self.views=[]; self.eph=[]
        async def send(self, t, view=None, ephemeral=False): self.msgs.append(t); self.views.append(view); self.eph.append(ephemeral)
    fu=FUpV(); nth=len(mA.thread.sent)
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9002, followup=fu)
    await b.on_folder_pick(intr, pA["n"], "cat", "Etudes")
    sub = fu.views[-1].children[0]
    assert sub.custom_id == f"af:sub:{pA['n']}" and [o.value for o in sub.item.options]==["Etudes/Master"], [o.value for o in sub.item.options]
    assert fu.eph[-1] and len(mA.thread.sent)==nth, "sous-dossiers visibles de Victor seul, rien dans le fil"
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9003)
    await b.on_folder_pick(intr, pA["n"], "sub", "Etudes/Master")
    assert st2.post_by_number(pA["n"])["status"]=="done" and "Master" in mA.content, mA.content
    # catégorie sans sous-dossier : rangé directement
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9004)
    await b.on_button(intr, "folder", pB["n"], None)
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9005)
    await b.on_folder_pick(intr, pB["n"], "cat", "Voyages")
    assert st2.post_by_number(pB["n"])["status"]=="done"
    # « créer Nom » écrit dans le fil
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), id=9006)
    await b.on_button(intr, "folder", pC["n"], None)
    before = len([l for l in g.svc.log if l[0]=="label.create"])
    await b.on_thread_message(st2.post_by_number(pC["n"]), "créer Documents Utiles/Voiture")
    created = [l[1]["name"] for l in g.svc.log if l[0]=="label.create"][before:]
    assert created == ["Documents Utiles","Documents Utiles/Voiture"], created
    assert st2.post_by_number(pC["n"])["status"]=="done"
    print("menu de dossiers + création OK")
    # mail disparu (404) + mail en erreur : les autres passent quand même
    from googleapiclient.errors import HttpError
    real_get = g.get_message
    def flaky(mid):
        if mid=="gone": raise HttpError(types.SimpleNamespace(status=404, reason="nf"), b"{}")
        if mid=="boom": raise RuntimeError("panne")
        return real_get(mid)
    g.get_message = flaky
    store["m11"]=msg("m11","Jean <jean@ex.fr>","Après")
    botmod.pipeline.next_batch = pipeline_next
    st2.set_pending(["gone","boom","m11"]); botmod.pipeline.detect_new = lambda gm, s: []
    sent_before=len(ch.sent); await b.poll_once()
    assert st2.is_processed("gone") and not st2.is_processed("boom") and "boom" in st2.get_pending()
    assert any("Après" in x for x in ch.sent[sent_before:])
    await b.poll_once(); await b.poll_once()
    assert st2.is_processed("boom") and "boom" not in st2.get_pending()
    g.get_message = real_get
    print("erreurs isolées OK")
    # réponse envoyée depuis Outlook → « Répondu », fil archivé, plus dans les rappels
    store["m13"]=msg("m13","Jean <jean@ex.fr>","Question")
    st2.set_pending(["m13"]); await b.poll_once()
    p13=[p for p in st2.open_posts() if p["gmail_id"]=="m13"][0]; m13=ch.msgs[int(p13["discord_id"])]
    assert m13.thread is None and "brouillon prêt" in m13.content and "Jeudi me va" in m13.content, "brouillon sur la carte, pas de fil"
    THREADS["tm13"]={"messages":[{"id":"m13","labelIds":["INBOX"],"internalDate":"1"},
                                 {"id":"r1","labelIds":["SENT"],"internalDate":str(int(time.time()*1000)+5000)}]}
    await b.check_replies()
    p13=st2.post_by_number(p13["n"]); assert p13["status"]=="replied" and "Répondu" in m13.content, m13.content
    ids=ids_of(m13.view); assert not any(x in i for i in ids for x in (":draft:", ":send:", ":qr:")), ids
    assert "Brouillon**" not in m13.content and m13.thread is None, "répondu : plus de brouillon sur la carte, pas de fil"
    for q in st2.open_posts(): st2.db.execute("UPDATE posts SET created_at=? WHERE n=?", (int(time.time())-7200, q["n"]))
    st2.db.commit()
    assert m13.content.startswith("<@42>"), "brouillon prêt : la carte te mentionne"
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp())
    await b.on_button(intr, "keep", p13["n"], None)
    assert st2.post_by_number(p13["n"])["status"]=="done"
    print("réponse détectée OK")
    # à un / à tous, réponses rapides, autre version, consigne : tout sur la carte
    store["m15"]=msg("m15","Jean <jean@ex.fr>","Équipe"); store["m15"]["payload"]["headers"].append({"name":"Cc","value":"paul@ex.fr"})
    st2.set_pending(["m15"]); await b.poll_once()
    p15=[p for p in st2.open_posts() if p["gmail_id"]=="m15"][0]; m15=ch.msgs[int(p15["discord_id"])]; n15=p15["n"]
    assert f"am:all:{n15}" in ids_of(m15.view) and "Réponse à l'expéditeur seul" in m15.content
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "all", n15, None)
    assert "Cc: paul@ex.fr" in base64.urlsafe_b64decode(g.svc.last_raw).decode() and "Réponse à tous" in m15.content, m15.content
    assert f"am:one:{n15}" in ids_of(m15.view) and m15.thread is None
    print("boutons à un / à tous OK")
    n0=len(calls)
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "qr", n15, 1)
    dc=calls[-1]["messages"][0]["content"]; assert len(calls)==n0+1 and "« Non, pas dispo »" in dc and "choisi par Victor" in dc, dc[-300:]
    assert not st2.get(f"writing:{n15}") and "Jeudi me va" in m15.content and m15.thread is None
    assert any("J'écris le brouillon" in e for e in m15.edits), "« J'écris… » affiché pendant la rédaction"
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "redo", n15, None)
    assert "brouillon_precedent" not in calls[-1]["messages"][0]["content"], "« Autre version » repart de zéro"
    modal=[]
    class RespModal(Resp):
        async def send_modal(self, m): modal.append(m)
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=RespModal()), "instr", n15, None)
    assert isinstance(modal[-1], botmod.InstructionModal)
    modal[-1].text._value="Plus court, propose vendredi"
    await modal[-1].on_submit(types.SimpleNamespace(response=Resp()))
    assert "Consigne de Victor pour cette réponse : Plus court, propose vendredi" in calls[-1]["messages"][0]["content"]
    print("réponses rapides + autre version + consigne OK")
    # carte très longue : jamais plus de 2000 caractères avec la mention, brouillon raccourci
    big={"sender_name":"X"*60,"subject":"S"*180,"state":"action","summary":"R"*400,"advice":"Répondre","advice_reason":"a"*120,
         "reply_hint":"h"*120,"gmail_id":"g1","draft_id":"d1","draft_msg_id":"dm","draft_text":("Ligne de brouillon assez longue.\n"*80),
         "others":[f"p{i}@ex.fr" for i in range(9)],"reply_all":True,
         "attachments":[{"name":"f"*90+".pdf","size":10,"id":"a"} for _ in range(6)]}
    txt=botmod.render(1, big); assert len("<@42> "+txt)<=2000 and "Brouillon" in txt and "[…]" in txt, len(txt)
    # cartes en cadre coloré : limites de Discord respectées, couleur selon l'urgence
    e=botmod.card_embed(1, big); assert len(e.title)<=256 and len(e.description)<=4096 and len(e)<=6000, len(e)
    assert "Brouillon" in e.description and e.color.value==botmod.CARD_COLORS["reply"] and e.url
    cc=botmod.card_color
    assert cc({"state":"suspect","draft_id":"d"})==botmod.CARD_COLORS["suspect"] and cc({"state":"action"})==botmod.CARD_COLORS["action"]
    assert cc({"state":"info","invite":{"x":1}})==botmod.CARD_COLORS["invite"] and cc({"state":"info"})==botmod.CARD_COLORS["info"]
    assert cc({"state":"info","sensitive":True})==botmod.CARD_COLORS["action"] and cc({"state":"inutile"})==botmod.CARD_COLORS["inutile"]
    assert botmod.card_embed(1, {**big, "status":"done"}) is None and botmod.card_content(1, {**big,"status":"done","note":"rangé"}, True).startswith("✅")
    assert botmod.card_content(1, {**big, "status":"pending"}, False) is None
    assert m15.embed is not None and m15.text.startswith("<@42>"), "carte en cadre, mention au-dessus pour la notification"
    # mail complet (ouvre un fil), puis envoi : confirmation visible de Victor seul, sous la carte
    intr = types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp())
    await b.on_button(intr, "full", n15, None); assert "Mail complet" in m15.thread.sent[-1] and "Bonjour, dispo jeudi" in m15.thread.sent[-1]
    nsend=len([l for l in g.svc.log if l[0]=="draft.send"]); nth=len(m15.thread.sent)
    fu=FUpV()
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), followup=fu), "send", n15, None)
    assert fu.eph[-1] and "Envoyer ce mail" in "".join(fu.msgs) and "Cc : paul@ex.fr" in "".join(fu.msgs), fu.msgs
    cids=[c.custom_id for c in fu.views[-1].children]; assert cids[0].startswith(f"am:confirm:{n15}:"), cids
    digest=int(cids[0].split(":")[-1]); assert len(m15.thread.sent)==nth, "confirmation hors du fil"
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==nsend, "rien n'est parti avant confirmation"
    # brouillon modifié entre l'aperçu et la confirmation → pas d'envoi, nouvelle confirmation
    saved=g.svc.last_raw; g.svc.last_raw=base64.urlsafe_b64encode(base64.urlsafe_b64decode(saved)+b"\nmodif").decode()
    fu=FUpV(); await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), followup=fu), "confirm", n15, digest)
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==nsend and "a changé" in "".join(fu.msgs), fu.msgs
    digest2=int(fu.views[-1].children[0].custom_id.split(":")[-1])
    # quelqu'un d'autre ne peut pas confirmer
    r=Resp(); await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=r), "confirm", n15, digest2)
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==nsend and r.msgs
    fu=FUpV(); await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), followup=fu), "confirm", n15, digest2)
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==nsend+1 and "Envoyé" in fu.msgs[-1]
    assert st2.post_by_number(n15)["status"]=="replied" and "Répondu" in m15.content and f"am:send:{n15}" not in ids_of(m15.view)
    r=Resp(); await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=r), "confirm", n15, digest2)
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==nsend+1, "pas de double envoi"
    assert (config.DATA_DIR/"sent.csv").exists()
    print("mail complet + envoi confirmé OK")

    # rendez-vous détecté → bouton agenda
    from datetime import datetime, timedelta
    future=(datetime.now()+timedelta(days=5)).strftime("%Y-%m-%d")
    assert llm.validate_event({"title":"Entretien","start":future+"T14:00"})["start"]==future+"T14:00"
    assert llm.validate_event({"title":"x","start":"2020-01-01T10:00"}) is None and llm.validate_event({"start":"n'importe"}) is None
    real_triage = llm.triage
    def tri(*a, **k):
        r = real_triage(*a, **k); r["event"] = {"title":"Entretien Acme","start":future+"T14:00","end":None,"all_day":False,"location":None}; return r
    botmod.pipeline.llm.triage = tri
    store["m16"]=msg("m16","Jean <jean@ex.fr>","Entretien"); st2.set_pending(["m16"]); await b.poll_once()
    botmod.pipeline.llm.triage = real_triage
    p16=[p for p in st2.open_posts() if p["gmail_id"]=="m16"][0]; m16=ch.msgs[int(p16["discord_id"])]
    assert "📅 Entretien Acme" in m16.content and f"am:cal:{p16['n']}" in ids_of(m16.view)
    created=[]
    botmod.create_calendar_event = lambda gm, ev, desc, attendees=None: created.append((ev, attendees)) or "https://cal/x"
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "cal", p16["n"], None)
    assert created and created[0][1] is None and "dans l'agenda" in m16.content
    assert f"am:cal:{p16['n']}" not in ids_of(m16.view) and m16.thread is None, "ajouté sans ouvrir de fil"
    print("agenda OK")

    # invitation pour un mail que Victor envoie
    sent=msg("s9","moi@exemple.fr","Entretien jeudi",labels=("SENT",),body="Parfait, rendez-vous jeudi à 14h dans nos bureaux.")
    sent["payload"]["headers"].append({"name":"To","value":"Paul <paul@ex.fr>"}); store["s9"]=sent; SENT_IDS.append("s9")
    botmod.llm.sent_event = lambda mid, to, subj, body: {"title":"Entretien Paul","start":future+"T14:00","end":None,"all_day":False,"location":None}
    b.state.set("sent_history_id","50"); nb=len(ch.sent); await b.check_sent_invites()
    ag=svc("agenda"); assert len(ch.sent)==nb+1 and "Invitation à envoyer" in ag.sent[-1] and "paul@ex.fr" in ag.sent[-1], ag.sent[-1]
    assert not ag.sent[-1].startswith("<@"), "proposition dans le salon, sans mention"
    inv_msg=ag.msgs[-1]; k=int(inv_msg.view.children[0].custom_id.split(":")[2])
    class FUp:
        def __init__(self): self.msgs=[]
        async def send(self, t, ephemeral=False): self.msgs.append(t)
    intr=types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=Resp(), message=inv_msg, followup=FUp())
    await b.on_button(intr, "inv", k, None); assert len(created)==1, "un autre utilisateur ne peut pas inviter"
    intr=types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=inv_msg, followup=FUp())
    await b.on_button(intr, "inv", k, None)
    assert created[-1][1]==["paul@ex.fr"] and "Invitation envoyée" in inv_msg.content and inv_msg.view is None
    await b.on_button(intr, "inv", k, None); assert len(created)==2, "pas de double invitation"
    nb=len(ag.sent); await b.check_sent_invites(); assert len(ag.sent)==nb, "un envoi n'est proposé qu'une fois"
    print("invitations OK")

    # relances du jour
    botmod.unanswered_sent = lambda gm, d: [{"thread_id":"tq","message_id":"q1","to":"Paul <paul@ex.fr>","subject":"Candidature","days":5,"body":"Je vous envoie mon CV demain."}]
    botmod.llm.followup_check = lambda c: [{**x,"expects_reply":True,"commitment":"envoyer le CV"} for x in c]
    await b.send_followups(); rl=svc("reminders")
    assert "Relances du jour" in rl.sent[-1] and "Candidature" in rl.sent[-1] and "envoyer le CV" in rl.sent[-1]
    await b.send_followups(); await b.send_followups(); nb=len(rl.sent); await b.send_followups()
    assert len(rl.sent)==nb, "3 rappels max par conversation"
    print("relances OK")

    # nettoyage 24 h après traitement
    config.CLEANUP_HOURS=24
    deleted=[]
    class PM:
        def __init__(self, i): self.i=i
        async def delete(self): deleted.append(self.i)
    ch.get_partial_message = lambda i: PM(i)
    done=[p for p in st2.done_posts()]; assert done
    await b.cleanup(); assert not deleted, "délai de 24 h pas encore écoulé"
    for p in done: b.state.set(f"done_at:{p['n']}", str(int(time.time())-25*3600))
    await b.cleanup(); assert len(deleted)==len(done)
    await b.cleanup(); assert len(deleted)==len(done), "pas de double suppression"
    print("nettoyage OK")

    # carte unique : le fil ne s'ouvre que pour la réponse ; envoyer puis ranger, fil fermé ensuite
    store["m17"]=msg("m17","Jean <jean@ex.fr>","Fil unique"); st2.set_pending(["m17"]); await b.poll_once()
    p17=[p for p in st2.open_posts() if p["gmail_id"]=="m17"][0]; m17=ch.msgs[int(p17["discord_id"])]
    assert m17.thread is None and f"am:full:{p17['n']}" in ids_of(m17.view) and f"af:cat:{p17['n']}" in ids_of(m17.view)
    await b.on_thread_message(st2.post_by_number(p17["n"]), "envoie")
    th=m17.thread; dg=int(th.views[-1].children[0].custom_id.split(":")[-1])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "confirm", p17["n"], dg)
    assert st2.post_by_number(p17["n"])["status"]=="replied" and not th.archived, "le fil reste ouvert après l'envoi"
    await b.check_replies(); assert st2.post_by_number(p17["n"])["status"]=="replied"
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "folder", p17["n"], None)
    first17 = st2.post_by_number(p17["n"])["folders"][0]  # « 1 » = premier dossier proposé
    await b.on_thread_message(st2.post_by_number(p17["n"]), "1")
    assert st2.post_by_number(p17["n"])["status"]=="done" and first17 in m17.content, m17.content
    assert th.archived and m17.view is None and m17.content.startswith("✅") and "<@42>" not in m17.content
    print("carte unique + fil à la demande OK")

    # mention à chaque mail + pièces jointes
    store["m18"]=msg("m18","Jean <jean@ex.fr>","Contrat")
    store["m18"]["payload"]["parts"].append({"mimeType":"application/pdf","filename":"Contrat.pdf","body":{"attachmentId":"A1","size":2048}})
    store["m18"]["payload"]["parts"].append({"mimeType":"video/mp4","filename":"Gros.mp4","body":{"attachmentId":"A2","size":50_000_000}})
    st2.set_pending(["m18"]); await b.poll_once()
    p18=[p for p in st2.open_posts() if p["gmail_id"]=="m18"][0]; m18=ch.msgs[int(p18["discord_id"])]
    assert m18.content.startswith("<@42>") and "📎 Contrat.pdf (2 Ko)" in m18.content, m18.content
    sent_files=[]; m18.thread=FakeThread()
    async def th_send(text, allowed_mentions=None, view=None, files=None):
        m18.thread.sent.append(text); sent_files.extend(files or [])
    m18.thread.send = th_send
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "att", p18["n"], None)
    assert [f.filename for f in sent_files]==["Contrat.pdf"] and "Gros.mp4" in m18.thread.sent[-1]
    print("mention + pièces jointes OK")

    # modification directe du brouillon (fenêtre)
    modal=[]
    class RespM(Resp):
        async def send_modal(self, m): modal.append(m)
    p18=st2.post_by_number(p18["n"])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=RespM()), "edit", p18["n"], None)
    assert modal and "Jeudi me va" in modal[0].body.default and "Victor" not in modal[0].body.default.split("\n")[-1]
    await b.save_edited_draft(p18["n"], "Bonjour Jean,\n\nTexte écrit par moi.\n\nBonne journée,")
    raw=base64.urlsafe_b64decode(g.svc.last_raw).decode()
    assert "Texte =C3=A9crit par moi" in raw or "Texte écrit par moi" in raw
    assert "Victor" in raw, "signature remise"
    print("modification directe OK")

    # bloquer un expéditeur
    store["m19"]=msg("m19","Promo <promo@boutique.fr>","Soldes")
    real_ign = botmod.pipeline.is_ignorable
    st2.set_pending(["m19"]); await b.poll_once()
    p19=[p for p in st2.open_posts() if p["gmail_id"]=="m19"][0]
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "blk", p19["n"], None)
    m19=ch.msgs[int(p19["discord_id"])]
    labels=[c.item.label for c in m19.thread.views[-1].children]; assert any("@boutique.fr" in l for l in labels), labels
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "blkc", p19["n"], 1)
    assert st2.post_by_number(p19["n"])["status"]=="done" and "@boutique.fr" in st2.rules("block")
    store["m20"]=msg("m20","News <news@boutique.fr>","Encore"); nb=len(ch.sent)
    st2.set_pending(["m20"]); await b.poll_once()
    assert len(ch.sent)==nb and ("trash","m20") in g.svc.log and st2.is_processed("m20")
    print("blocage OK")

    # bilan du soir : coûts + mails écartés, « retiens N »
    store["m21"]=msg("m21","Info <info@asso.fr>","Newsletter asso",labels=("INBOX","CATEGORY_PROMOTIONS"))
    st2.set_pending(["m21"]); await b.poll_once()
    created_threads={}
    async def ch_send(text=None, **k):
        m=await FakeChannel.send(ch, text, **k)
        async def ct(name, auto_archive_duration):
            t=FakeThread(); t.id=m.id+5000; created_threads[t.id]=t; m.thread=t; return t
        m.create_thread=ct; return m
    ch.send=ch_send
    b.get_channel=lambda i: ch.threads.get(i) or created_threads.get(i) or (ch.msgs[i].thread if i in ch.msgs and ch.msgs[i].thread else None)
    await b.evening_report()
    rep=svc("report").sent; assert len(rep)==1, rep
    dig=rep[0]; assert dig.startswith("<@42>") and "Bilan du" in dig and "aujourd'hui (budget" in dig, dig
    assert "info@asso.fr" not in dig and "news@boutique.fr" in dig and "retiens 3" in dig, dig
    assert not [t for t in ch.threads.values() if t.name in botmod.SERVICES.values()], "aucun fil de service créé"
    print("bilan du soir OK")

    # lot : les pubs arrivent sur UNE carte (sans mention), rien n'est touché avant ton clic
    k21=int(b.state.get("lot_open")); lot=b.lot(k21); lm=ch.msgs[int(lot["discord_id"])]
    assert "Newsletter asso" in lm.content and "<@42>" not in lm.content and "tout supprimer" in lm.content, lm.content
    assert not [l for l in g.svc.log if l[1:2]==("m21",)], "rien de déplacé sans Victor"
    for mid, subj in (("lt1","Soldes"),("lt2","Bons plans"),("lt3","Ventes privées")):
        store[mid]=msg(mid,f"Shop <shop@{mid}.fr>",subj,labels=("INBOX","CATEGORY_PROMOTIONS"))
        store[mid]["payload"]["headers"] += [{"name":"List-Unsubscribe","value":f"<https://{mid}.fr/u>"},
                                             {"name":"List-Unsubscribe-Post","value":"List-Unsubscribe=One-Click"}]
    nb=len(ch.sent); st2.set_pending(["lt1","lt2","lt3"]); await b.poll_once()
    assert len(ch.sent)==nb and int(b.state.get("lot_open"))==k21, "même heure : même carte, pas de nouveau message"
    assert all(s in lm.content for s in ("Soldes","Bons plans","Ventes privées")) and "4 mail(s)" in lm.content, lm.content
    ids=[c.custom_id for c in lm.view.children]; assert ids==[f"am:lotdel:{k21}", f"am:lotkeep:{k21}", f"al:out:{k21}"], ids
    # sortir « Bons plans » du lot : il reçoit sa carte complète (trié par le modèle)
    sel=lm.view.children[2]; idx=[o.value for o in sel.item.options if "Bons plans" in o.label][0]
    intr=types.SimpleNamespace(id=777001, user=types.SimpleNamespace(id=42), response=Resp(), data={"values":[idx]}, client=b)
    nb=len(ch.sent); await sel.callback(intr)
    assert len(ch.sent)==nb+1 and "Bons plans" in ch.sent[-1] and "Je propose" in ch.sent[-1], ch.sent[-1:]
    assert "Bons plans" not in lm.content and "1 déjà sorti" in lm.content, lm.content
    # quelqu'un d'autre ne peut rien faire ; « Ventes privées » rangé entre-temps dans Outlook : pas touché
    r=Resp(); await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=r), "lotdel", k21, None)
    assert r.msgs and lot_open_n(b.lot(k21))==3
    store["lt3"]["labelIds"]=["Label_1"]
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "lotdel", k21, None)
    assert ("trash","m21") in g.svc.log and ("trash","lt1") in g.svc.log and ("trash","lt3") not in g.svc.log
    lot=b.lot(k21); assert lot["done"] and lm.view is None and lm.content.startswith(f"✅ **Lot #{k21}**") and "2 supprimé(s)" in lm.content, lm.content
    assert st2.decisions_for("shop@lt1.fr", 5)[0]["action"]=="Corbeille" and json.loads(st2.get("unsub:shop@lt1.fr"))["count"]==1
    # lot traité : le prochain mail ouvre une nouvelle carte ; « Tout garder » les garde dans la boîte
    store["lt4"]=msg("lt4","Shop <shop@lt4.fr>","Nouveautés",labels=("INBOX","CATEGORY_SOCIAL"))
    nb=len(ch.sent); st2.set_pending(["lt4"]); await b.poll_once()
    k2=int(b.state.get("lot_open")); assert k2==k21+1 and len(ch.sent)==nb+1
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "lotkeep", k2, None)
    assert b.lot(k2)["done"] and ("trash","lt4") not in g.svc.log and "gardé(s)" in ch.msgs[int(b.lot(k2)["discord_id"])].content
    # autonomie accordée pour un expéditeur de pubs : traité seul, sans carte
    st2.set("auto:shop@lt5.fr", "Corbeille"); store["lt5"]=msg("lt5","Shop <shop@lt5.fr>","Promo",labels=("INBOX","CATEGORY_PROMOTIONS"))
    nb=len(ch.sent); st2.set_pending(["lt5"]); await b.poll_once()
    assert ("trash","lt5") in g.svc.log and len(ch.sent)==nb and b.lot(k2)["done"]
    # nettoyage : la carte d'un lot traité disparaît après CLEANUP_HOURS
    dels=[]
    class PM2:
        def __init__(self, i): self.i=i
        async def delete(self): dels.append(self.i)
    ch.get_partial_message=lambda i: PM2(i)
    lot=b.lot(k21); lot["done_at"]=int(time.time())-25*3600; b.save_lot(k21, lot)
    await b.cleanup(); assert int(lot["discord_id"]) in dels and b.lot(k21)["cleaned"]
    print("carte de lot OK")
    # menu « Plus d'actions » : choisir « Voir le mail complet »
    store["m22"]=msg("m22","Jean <jean@ex.fr>","Menu"); st2.set_pending(["m22"]); await b.poll_once()
    p22=[p for p in st2.open_posts() if p["gmail_id"]=="m22"][0]; m22=ch.msgs[int(p22["discord_id"])]
    menu=[c for c in m22.view.children if getattr(c,"custom_id","").startswith("am:menu:")][0]
    intr=types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), data={"values":["full"]}, client=b)
    await menu.callback(intr)
    assert "Mail complet" in m22.thread.sent[-1]
    print("menu OK")
    # même clic transmis deux fois par discord.py : traité une seule fois ; mail au corps vide
    class StrictResp(Resp):
        async def defer(self):
            if self.deferred: raise RuntimeError("Interaction has already been acknowledged")
            self.deferred=True
    store["m23"]=msg("m23","Marc Durand <marc@ex.fr>","Journée débarras",body="")
    st2.set_pending(["m23"]); await b.poll_once()
    p23=[p for p in st2.open_posts() if p["gmail_id"]=="m23"][0]; m23=ch.msgs[int(p23["discord_id"])]
    menu=[c for c in m23.view.children if getattr(c,"custom_id","").startswith("am:menu:")][0]
    intr=types.SimpleNamespace(id=987654, user=types.SimpleNamespace(id=42), response=StrictResp(), data={"values":["full"]}, client=b)
    nb=0
    await asyncio.gather(menu.callback(intr), menu.callback(intr))
    full=[x for x in m23.thread.sent[nb:] if "Mail complet" in x]
    assert len(full)==1 and "corps du mail est vide" in full[0], m23.thread.sent[nb:]
    print("double clic + mail vide OK")
    # chaque identifiant de bouton ou de menu ne doit correspondre qu'à UN seul élément dynamique
    pats=[botmod.ActionButton.__discord_ui_compiled_template__, botmod.MenuSelect.__discord_ui_compiled_template__,
          botmod.FolderSelect.__discord_ui_compiled_template__]
    pats.append(botmod.LotSelect.__discord_ui_compiled_template__)
    for cid in ["am:menu:8","am:keep:8","am:f:8:0","am:nf:8","af:cat:8","af:sub:8","am:confirm:8:123","am:auto:3","am:blkc:8:1",
                "am:lotdel:3","am:lotkeep:3","al:out:3"]:
        assert sum(1 for pt in pats if pt.fullmatch(cid))==1, cid
    print("un seul gestionnaire par identifiant OK")

    # invitation .ics (style Outlook) : date lue, carte Accepter / Peut-être / Refuser
    from mail import ics as icsmod
    ICS=("BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VTIMEZONE\r\nTZID:Romance Standard Time\r\nEND:VTIMEZONE\r\n"
         "BEGIN:VEVENT\r\nORGANIZER;CN=Marc Durand:mailto:marc@ex.fr\r\nATTENDEE;CN=Victor:mailto:moi@exemple.fr\r\n"
         "SUMMARY;LANGUAGE=fr-FR:Journée débarras\r\n  maison Annecy\r\nDTSTART;TZID=Romance Standard Time:20271206T090000\r\n"
         "DTEND;TZID=Romance Standard Time:20271206T180000\r\nUID:040000008200E00074C5B7101A82E008ABC\r\n"
         "LOCATION:Annecy\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    inv=icsmod.parse(ICS)
    assert inv["title"]=="Journée débarras maison Annecy" and inv["start"]=="2027-12-06T09:00" and inv["end"]=="2027-12-06T18:00", inv
    assert inv["organizer"]=="Marc Durand" and inv["location"]=="Annecy" and "09:00–18:00" in icsmod.fmt(inv)
    utc=icsmod.parse("BEGIN:VEVENT\nUID:x\nDTSTART:20270701T080000Z\nEND:VEVENT")
    assert utc["start"]=="2027-07-01T10:00", utc
    allday=icsmod.parse("BEGIN:VEVENT\nUID:y\nDTSTART;VALUE=DATE:20271224\nDTEND;VALUE=DATE:20271226\nEND:VEVENT")
    assert allday["all_day"] and "→" in icsmod.fmt(allday), icsmod.fmt(allday)
    ATTACH["ICS1"]=ICS.encode()
    store["m24"]=msg("m24","Marc Durand <marc@ex.fr>","Journée débarras",body="")
    store["m24"]["payload"]["parts"].append({"mimeType":"application/ics","filename":"invite.ics","body":{"attachmentId":"ICS1","size":900}})
    st2.set_pending(["m24"]); await b.poll_once()
    p24=[p for p in st2.open_posts() if p["gmail_id"]=="m24"][0]; m24=ch.msgs[int(p24["discord_id"])]
    assert "📨 **Invitation** : Journée débarras maison Annecy · lun 06/12 09:00–18:00" in m24.content, m24.content
    rsvp=[c for c in m24.view.children if c.custom_id.startswith("am:rsvp:")]
    assert [c.custom_id for c in rsvp]==[f"am:rsvp:{p24['n']}:{i}" for i in range(3)] and m24.thread is None, "Accepter / Peut-être / Refuser sur la carte"
    answers=[]
    botmod.respond_invite=lambda gm, i, a: answers.append(a) or ("updated","https://cal/e")
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=m24), "rsvp", p24["n"], 0)
    assert answers==["accept"] and "acceptée" in m24.content and m24.thread is None
    rsvp=[c for c in m24.view.children if c.custom_id.startswith("am:rsvp:")]
    assert "(choisi)" in rsvp[0].item.label and len(rsvp)==3, "la carte garde ses autres boutons"
    # invitation absente de l'agenda : seul cas où un fil s'ouvre (l'organisateur n'est pas prévenu)
    botmod.respond_invite=lambda gm, i, a: answers.append(a) or ("imported","https://cal/e")
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=m24), "rsvp", p24["n"], 1)
    assert m24.thread and "pas été prévenu" in m24.thread.sent[-1]
    print("invitation .ics OK")

    # respond_invite : événement déjà dans l'agenda → réponse + organisateur prévenu ; absent → import
    calls_cal=[]
    class FakeCal:
        def __init__(self, items): self.items=items
        def events(self): return self
        def list(self, **k): calls_cal.append(("list",k)); return Exec({"items": self.items})
        def patch(self, **k): calls_cal.append(("patch",k)); return Exec({"htmlLink":"L"})
        def import_(self, **k): calls_cal.append(("import",k)); return Exec({"htmlLink":"L2"})
    real_build=gmail_client.build
    gmail_client.build=lambda *a, **k: FakeCal([{"id":"E1","attendees":[{"email":"moi@exemple.fr","self":True,"responseStatus":"needsAction"}]}])
    r=gmail_client.respond_invite(g, inv, "accept")
    pt=[c for c in calls_cal if c[0]=="patch"][-1][1]
    assert r[0]=="updated" and pt["sendUpdates"]=="all" and pt["body"]["attendees"][0]["responseStatus"]=="accepted"
    gmail_client.build=lambda *a, **k: FakeCal([])
    r=gmail_client.respond_invite(g, inv, "maybe"); assert r[0]=="imported" and calls_cal[-1][1]["body"]["iCalUID"]==inv["uid"]
    r=gmail_client.respond_invite(g, inv, "decline"); assert r[0]=="not_in_calendar"
    gmail_client.build=real_build
    print("réponse agenda OK")
    # délai réseau isolé : pas d'alerte ; 3 échecs d'affilée : une alerte
    real_po=b.poll_once; n_alert=len(ch.sent); b.last_error_alert=0
    async def boom(): raise TimeoutError()
    b.poll_once=boom; config.POLL_SECONDS=0
    async def one_round():
        try: await b.poll_once(); b.poll_failures=0
        except Exception:
            b.poll_failures+=1
            if b.poll_failures==3: await b.alert("échec")
    await one_round(); assert len(ch.sent)==n_alert
    await one_round(); await one_round(); assert len(ch.sent)==n_alert+1
    b.poll_once=real_po; config.POLL_SECONDS=120
    print("alerte seulement si ça dure OK")
    # plus aucun mail écarté sans Victor : l'ancien réglage FILTERED_ACTION n'a plus d'effet
    for setting in ("dossier", "corbeille"):
        config.FILTERED_ACTION=setting; mid=f"m5{setting[0]}"
        store[mid]=msg(mid,"Promo <promo@shop.fr>","Soldes -50%",labels=("INBOX","CATEGORY_PROMOTIONS","UNREAD"))
        nlog=len(g.svc.log); st2.set_pending([mid]); await b.poll_once()
        assert not [l for l in g.svc.log[nlog:] if l[0] in ("trash","modify")], g.svc.log[nlog:]
        assert not [x for x in st2.filtered(pipeline._today()) if x["mid"]==mid]
    # un mail de moi-même : ni carte, ni lot, ni déplacement
    store["m52"]=msg("m52","Moi <moi@exemple.fr>","Note",labels=("INBOX",)); nlog=len(g.svc.log); nb=len(ch.sent)
    st2.set_pending(["m52"]); await b.poll_once()
    assert not [l for l in g.svc.log[nlog:] if l[0] in ("trash","modify")] and len(ch.sent)==nb
    config.FILTERED_ACTION="aucun"
    print("plus de mails écartés OK")

    # ---- automatisations ----
    real_triage2 = llm.triage
    def tri_kind(kind, needs=False, state="info"):
        def f(*a, **kw):
            r = real_triage2(*a, **kw); r.update(needs_reply=needs, state=state, sensitive=False, advice="Corbeille", kind=kind); return r
        return f
    # 1) autonomie par type (newsletters de 3 expéditeurs différents)
    config.AUTONOMY_THRESHOLD = 3
    botmod.pipeline.llm.triage = tri_kind("newsletter")
    for i in range(3):
        mid=f"nl{i}"; store[mid]=msg(mid,f"News {i} <news{i}@site{i}.fr>","Lettre"); st2.set_pending([mid]); await b.poll_once()
        pl=[p for p in st2.open_posts() if p["gmail_id"]==mid][0]
        await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "trash", pl["n"], None)
    lt=svc("learning"); assert any("par type" in x and "newsletters" in x for x in lt.sent), lt.sent[-2:]
    om=lt.heads[max(lt.heads)]; k=int(om.view.children[0].custom_id.split(":")[2])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=om), "auto", k, None)
    assert st2.get("auto:type:newsletter")=="Corbeille"
    store["nl9"]=msg("nl9","Inconnu <hello@nouveau.fr>","Lettre"); nb=len(ch.sent); st2.set_pending(["nl9"]); await b.poll_once()
    assert len(ch.sent)==nb and ("trash","nl9") in g.svc.log, "nouvel expéditeur, même type : traité seul"
    print("autonomie par type OK")
    # 1 bis) autonomie par dossier : 5 bons rangements d'affilée → proposée ; ensuite RANGER seul, même un mail sensible
    def tri_fold(sens=False, state="info", needs=False):
        def f(*a, **kw):
            r = real_triage2(*a, **kw); r.update(needs_reply=needs, state=state, sensitive=sens, advice="Ranger dans Voyages",
                                                 kind="autre", folders=["Voyages"]); return r
        return f
    for i in range(5):
        st2.record_decision(0, f"z{i}@ex.fr", "Ranger dans Etudes/Master", "Ranger dans Etudes/Master", "info", False)
    assert botmod.learn.folder_streak(st2, "Etudes/Master")==5 and botmod.learn.folder_candidate(st2, "Etudes/Master")
    st2.record_decision(0, "z9@ex.fr", "Ranger dans Etudes/Master", "Garder", "info", False)
    assert botmod.learn.folder_streak(st2, "Etudes/Master")==0 and not botmod.learn.folder_candidate(st2, "Etudes/Master"), "une erreur remet à zéro"
    botmod.pipeline.llm.triage = tri_fold()
    for i in range(5):
        mid=f"fo{i}"; store[mid]=msg(mid,f"Agence {i} <billets{i}@agence{i}.fr>","Billet"); st2.set_pending([mid]); await b.poll_once()
        pf=[p for p in st2.open_posts() if p["gmail_id"]==mid][0]; assert pf["advice"]=="Ranger dans Voyages"
        before=len(svc("learning").sent)
        await b.apply(pf, "move", "Voyages")
        if i<4: assert not any("dossier Voyages" in x for x in svc("learning").sent[before:]), i
    lt=svc("learning"); off=[m for m in lt.msgs if "Autonomie proposée pour le dossier Voyages" in m.content]
    assert off and "jamais supprimé" in off[-1].content, lt.sent[-1:]
    k=int(off[-1].view.children[0].custom_id.split(":")[2])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=off[-1]), "auto", k, None)
    assert st2.get("auto:dossier:Voyages")=="Ranger dans Voyages" and "retire autonomie dossier Voyages" in off[-1].content
    # facture sensible : rangée seule, aucune carte ; un mail « à traiter » ou à répondre garde sa carte
    botmod.pipeline.llm.triage = tri_fold(sens=True)
    store["fs1"]=msg("fs1","Compagnie <factures@cie.fr>","Facture billet"); nb=len(ch.sent); nlog=len(g.svc.log)
    st2.set_pending(["fs1"]); await b.poll_once()
    assert len(ch.sent)==nb and any(l[0]=="modify" and l[1]=="fs1" and "Label_1" in l[2].get("addLabelIds",[]) for l in g.svc.log[nlog:])
    assert not [l for l in g.svc.log[nlog:] if l[0]=="trash"], "jamais supprimé"
    it=[x for x in st2.filtered(pipeline._today()) if x["mid"]=="fs1"][0]
    assert it["autokey"]=="auto:dossier:Voyages" and it["folder"]=="Voyages" and "rangé dans Voyages" in it["reason"]
    for mid, kw in (("fs2", {"state":"action"}), ("fs3", {"needs":True}), ("fs4", {"state":"suspect"})):
        botmod.pipeline.llm.triage = tri_fold(**kw); store[mid]=msg(mid,"Compagnie <factures@cie.fr>","Autre")
        nb=len(ch.sent); st2.set_pending([mid]); await b.poll_once(); assert len(ch.sent)==nb+1, mid
    # dossier disparu : la carte arrive comme d'habitude
    st2.set("auto:dossier:Inconnu","Ranger dans Inconnu")
    def tri_unknown(*a, **kw):
        r=real_triage2(*a, **kw); r.update(needs_reply=False, state="info", sensitive=False, advice="Ranger dans Inconnu", kind="autre"); return r
    botmod.pipeline.llm.triage = tri_unknown; store["fs5"]=msg("fs5","X <x@x.fr>","Y"); nb=len(ch.sent)
    st2.set_pending(["fs5"]); await b.poll_once(); assert len(ch.sent)==nb+1, "dossier introuvable : carte"
    st2.set("auto:dossier:Inconnu","")
    # « annule 1 » au bilan : le mail revient dans la boîte (sorti du dossier) et l'autonomie du dossier est retirée
    st2.set("digest_last", json.dumps([it])); nlog=len(g.svc.log)
    botmod.pipeline.llm.triage = tri_fold(sens=True)
    await b.on_message(types.SimpleNamespace(content="annule 1", channel=ch, author=types.SimpleNamespace(id=42, bot=False)))
    assert not st2.get("auto:dossier:Voyages") and "dossier Voyages" in ch.sent[-2], ch.sent[-2:]
    assert any(l[0]=="modify" and l[1]=="fs1" and "Label_1" in l[2].get("removeLabelIds",[]) and "INBOX" in l[2].get("addLabelIds",[]) for l in g.svc.log[nlog:])
    # « retire autonomie dossier Voyages »
    st2.set("auto:dossier:Voyages","Ranger dans Voyages")
    await b.on_message(types.SimpleNamespace(content="retire autonomie dossier voyages", channel=ch, author=types.SimpleNamespace(id=42, bot=False)))
    assert not st2.get("auto:dossier:Voyages") and "retirée" in ch.sent[-1], ch.sent[-1]
    assert "Dossier Etudes/Master" not in botmod.learn.progress_report(st2)
    botmod.pipeline.llm.triage = real_triage2
    for p_ in st2.open_posts():  # on range le décor de ce test pour les suivants
        if p_["gmail_id"].startswith(("fs", "fo")): st2.update_post(p_["n"], status="done", note="test")
    print("autonomie par dossier OK")

    # 2) périssables : code de vérification → corbeille après le délai
    botmod.pipeline.llm.triage = tri_kind("code")
    store["cd1"]=msg("cd1","Banque <secure@banque.fr>","Votre code"); st2.set_pending(["cd1"]); await b.poll_once()
    pc=[p for p in st2.open_posts() if p["gmail_id"]=="cd1"][0]
    items=json.loads(st2.get("perish")); assert any(x["mid"]=="cd1" and x["kind"]=="code" for x in items)
    for x in items: x["due"]=0
    st2.set("perish", json.dumps(items)); await b.process_perish()
    assert ("trash","cd1") in g.svc.log and st2.post_by_number(pc["n"])["status"]=="done"
    assert any("périmé" in x["reason"] for x in st2.filtered(pipeline._today()))
    print("périssables OK")

    # 3) désinscription proposée après N mails jetés ou écartés
    config.UNSUB_THRESHOLD=2
    for i in range(2):
        mid=f"us{i}"; store[mid]=msg(mid,"Promo <promo@spam.fr>","Offre",labels=("INBOX","CATEGORY_PROMOTIONS"))
        store[mid]["payload"]["headers"] += [{"name":"List-Unsubscribe","value":"<https://spam.fr/u?x=1>, <mailto:u@spam.fr>"},
                                             {"name":"List-Unsubscribe-Post","value":"List-Unsubscribe=One-Click"}]
        st2.set_pending([mid]); await b.poll_once()
    assert not json.loads(st2.get("unsub:promo@spam.fr") or "null"), "pas compté tant que Victor n'a rien supprimé"
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "lotdel",
                      int(b.state.get("lot_open")), None)
    await b.propose_unsubscribes(); lt=svc("learning"); assert "Se désabonner de promo@spam.fr" in lt.sent[-1]
    om=lt.heads[max(lt.heads)]; k=int(om.view.children[0].custom_id.split(":")[2])
    posted=[]; botmod.unsubscribe_one_click=lambda url: posted.append(url) or 200
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=om), "unsub", k, None)
    assert posted==["https://spam.fr/u?x=1"] and "promo@spam.fr" in st2.rules("block") and "Désabonnement demandé" in om.content
    c0=sum("Se désabonner de promo@spam.fr" in x for x in lt.sent); await b.propose_unsubscribes()
    assert sum("Se désabonner de promo@spam.fr" in x for x in lt.sent)==c0, "pas de double proposition"
    print("désinscription OK")

    # 4) briefing du matin + relance prête
    botmod.pipeline.llm.triage = real_triage2
    botmod.agenda_today=lambda gm, days=1: [{"title":"Cours data","start":"2027-01-01T09:00:00+01:00","all_day":False,"location":"Campus"}]
    sentm=msg("sx1","Moi <moi@exemple.fr>","Candidature data",labels=("SENT",),body="Bonjour, je vous envoie ma candidature.")
    sentm["payload"]["headers"].append({"name":"To","value":"RH Corp <rh@corp.fr>"}); store["sx1"]=sentm
    botmod.unanswered_sent=lambda gm, d: [{"thread_id":"tsx","message_id":"sx1","to":"RH Corp <rh@corp.fr>","subject":"Candidature data","days":6,"body":"..."}]
    botmod.llm.followup_check=lambda c: [{**x,"expects_reply":True,"commitment":""} for x in c]
    nb=len(ch.sent); await b.send_briefing()
    br=svc("briefing").sent[-1]
    assert br.startswith("<@42>") and "Ta journée" in br and "Cours data" in br and "relance(s) prête(s)" in br, br
    rel=[x for x in ch.sent[nb:] if "Relance à" in x]; assert rel, ch.sent[nb:]
    raw=base64.urlsafe_b64decode(g.svc.last_raw).decode(); assert "To: RH Corp <rh@corp.fr>" in raw or "rh@corp.fr" in raw.split("Subject")[0], raw[:300]
    nb=len(ch.sent); await b.send_briefing(); assert not [x for x in ch.sent[nb:] if "Relance à" in x], "une seule relance par conversation"
    # « Valider les propositions » : la liste d'abord (toi seul), rien n'est fait avant la confirmation
    bm=svc("briefing").msgs[-1]; plan=b.advice_plan()
    assert plan, "des mails en attente à ce stade du scénario"
    if plan:
        assert [c.custom_id for c in bm.view.children]==["am:okall:0"], bm.view.children
        class RespV(Resp):
            async def send_message(self, t, view=None, ephemeral=False): self.msgs.append(t); self.view=view; self.eph=ephemeral
        nlog=len(g.svc.log); r=RespV()
        await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=r, message=bm), "okall", 0, None)
        assert r.eph and "Je vais appliquer" in r.msgs[-1] and len(g.svc.log)==nlog, "rien d'appliqué avant confirmation"
        assert [c.custom_id for c in r.view.children]==["am:okallgo:0"]
        r2=Resp(); fu=FUpV()
        await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=r2, followup=fu), "okallgo", 0, None)
        assert r2.msgs and not fu.msgs, "réservé à Victor"
        await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), followup=fu), "okallgo", 0, None)
        assert fu.eph[-1] and "Appliqué" in fu.msgs[-1] and not b.advice_plan(), fu.msgs
    assert not b.waiting_offers() or all(m["key"]!="briefing" for m in b.waiting_offers())
    print("briefing + relance + valider tout OK")
    # tableau de bord : toujours le dernier message du salon, modifié sur place, republié en bas si besoin
    await b.update_dashboard(force=True); did=int(b.state.get("dash_id")); dm=ch.msgs[did]
    assert "Tableau de bord" in dm.content and dm.embed is not None and not (dm.text or "").startswith("<@"), dm.content
    opn=[p for p in st2.open_posts() if p["status"]!="done"]
    if opn:
        assert f"/{opn[0]['discord_id']}>" in dm.content or "autre(s)" in dm.content, dm.content
    nb=len(ch.sent); ne=len(dm.edits); await b.update_dashboard()
    assert len(ch.sent)==nb and len(dm.edits)==ne, "rien n'a changé : aucun appel à Discord"
    ch.__dict__.pop("get_partial_message", None)  # remis à la version de FakeChannel (les tests d'avant l'ont remplacé)
    await ch.send("un autre message"); await b.update_dashboard()
    did2=int(b.state.get("dash_id")); assert did2!=did and did not in ch.msgs and ch.last_message_id==did2, "republié tout en bas"
    assert str(did2) in b.known_messages(), "jamais effacé par le nettoyage"
    e=botmod.dashboard_embed([], 0, 0, 0, "https://d/c", botmod.datetime(2026,12,7,9,0))
    assert "Tout est traité" in e.description and "09:00" in e.footer.text
    e=botmod.dashboard_embed([("action",{"n":3,"sender_name":"Banque","subject":"Virement [urgent]","discord_id":"77"}),
                              ("info",{"n":4,"sender_name":"Asso","subject":"Info","discord_id":"78"})], 2, 1, 2, "https://d/c", botmod.datetime(2026,12,7,9,0))
    assert "**1** 🔴" in e.description and "**2** lot(s)" in e.description and "**1** proposition" in e.description
    assert e.description.index("#3 Banque") < e.description.index("#4 Asso") and "(<https://d/c/77>)" in e.description and "[urgent]" not in e.description
    assert e.color.value==botmod.CARD_COLORS["action"] and [c.custom_id for c in botmod.dashboard_view(2).children]==["am:okall:0"]
    assert botmod.dashboard_view(0) is None
    print("tableau de bord OK")

    # 5) grand ménage : carte à 3 choix (supprimer / archiver / garder encore)
    olds=[{"mid":f"old{i}","from":f"Exp {i}","subject":f"Vieux {i}"} for i in range(1,6)]
    for x in olds: store[x["mid"]]=msg(x["mid"], f"{x['from']} <e{x['mid']}@ex.fr>", x["subject"])
    botmod.inbox_older=lambda gm, days=14, limit=30: [dict(x) for x in olds]
    archived=[]; botmod.archive=lambda gm, mid: archived.append(mid)
    await b.send_sweep(); sw=svc("sweep").msgs[-1]; k=int(b.state.get("sweep_counter"))
    assert "Grand ménage" in sw.content and "Vieux 5" in sw.content and not sw.content.startswith("<@"), sw.content
    assert [c.custom_id for c in sw.view.children]==[f"am:sweepdel:{k}", f"am:sweep:{k}", f"as:keep:{k}"]
    assert any(m["id"]==str(sw.id) for m in b.waiting_offers()), "en attente tant que rien n'est fait"
    # « archive 1 » écrit dans le salon
    await b.on_message(types.SimpleNamespace(content="archive 1", channel=ch, author=types.SimpleNamespace(id=42, bot=False)))
    assert archived==["old1"] and "~~1. Exp 1" in sw.content, sw.content
    # garder encore old2 (menu) : quelqu'un d'autre ne peut pas
    sel=sw.view.children[2]; idx=[o.value for o in sel.item.options if "Vieux 2" in o.label][0]
    r=Resp(); await sel.callback(types.SimpleNamespace(id=778001, user=types.SimpleNamespace(id=7), response=r, data={"values":[idx]}, client=b, message=sw))
    assert r.msgs and b.sweep(k)["items"][1]["st"]=="open"
    fu=FUpV(); await sel.callback(types.SimpleNamespace(id=778002, user=types.SimpleNamespace(id=42), response=Resp(), data={"values":[idx]}, client=b, message=sw, followup=fu))
    assert b.sweep(k)["items"][1]["st"]=="kept" and float(b.state.get("sweepkeep:old2"))>time.time()+86400 and fu.eph[-1], fu.msgs
    # old3 rangé entre-temps dans Outlook : « Tout supprimer » n'y touche pas
    store["old3"]["labelIds"]=["Label_1"]; nlog=len(g.svc.log); fu=FUpV()
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=sw, followup=fu), "sweepdel", k, None)
    trashed=[l[1] for l in g.svc.log[nlog:] if l[0]=="trash"]
    assert trashed==["old4","old5"], g.svc.log[nlog:]
    assert sw.view is None and sw.content.startswith(f"✅ **Grand ménage #{k}**") and "2 supprimé(s)" in sw.content and "1 gardé(s)" in sw.content, sw.content
    assert "corbeille" in fu.msgs[-1] and "déjà rangé" in fu.msgs[-1], fu.msgs
    assert not any(m["id"]==str(sw.id) for m in b.waiting_offers()), "ménage fini : plus en attente"
    # le ménage suivant ne repropose pas old2 (gardé encore) ; « ménage » écrit le relance tout de suite
    await b.on_message(types.SimpleNamespace(content="ménage", channel=ch, author=types.SimpleNamespace(id=42, bot=False)))
    sw2=svc("sweep").msgs[-1]; assert "Vieux 2" not in sw2.content and "Vieux 4" in sw2.content, sw2.content
    botmod.inbox_older=lambda gm, days=14, limit=30: []
    await b.on_message(types.SimpleNamespace(content="ménage", channel=ch, author=types.SimpleNamespace(id=42, bot=False)))
    assert "Rien à ranger" in svc("sweep").sent[-1]
    print("grand ménage OK")

    # 6) invitation de la famille acceptée automatiquement
    config.GREETINGS=[("Marc Durand","Salut Papa")]
    answers.clear(); botmod.respond_invite=lambda gm, i, a: answers.append(a) or ("updated","https://cal/e")
    ATTACH["ICS2"]=ICS.replace("UID:040000008200E00074C5B7101A82E008ABC","UID:famille-2").encode()
    store["fa1"]=msg("fa1","Marc Durand <marc@ex.fr>","Repas de Noël",body="")
    store["fa1"]["payload"]["parts"].append({"mimeType":"text/calendar","filename":"invite.ics","body":{"attachmentId":"ICS2","size":900}})
    st2.set_pending(["fa1"]); await b.poll_once()
    pf=[p for p in st2.open_posts() if p["gmail_id"]=="fa1"][0]; mf=ch.msgs[int(pf["discord_id"])]
    assert answers==["accept"] and "acceptée automatiquement (famille)" in mf.content and mf.thread is None, mf.content
    store["fa2"]=msg("fa2","Inconnu <x@autre.fr>","Réunion",body="")
    ATTACH["ICS3"]=ICS.replace("UID:040000008200E00074C5B7101A82E008ABC","UID:autre-3").replace("marc@ex.fr","x@autre.fr").encode()
    store["fa2"]["payload"]["parts"].append({"mimeType":"text/calendar","filename":"invite.ics","body":{"attachmentId":"ICS3","size":900}})
    st2.set_pending(["fa2"]); await b.poll_once(); assert answers==["accept"], "pas d'acceptation auto hors famille"
    config.GREETINGS=[]
    print("invitations famille acceptées OK")

    # apprentissage : décisions → conseil informé → autonomie proposée → action seule → annulation
    from mail import learn
    config.AUTONOMY_THRESHOLD = 3
    real_triage = llm.triage
    def tri_info(*a, **kw):
        r = real_triage(*a, **kw); r.update(needs_reply=False, state="info", sensitive=False, advice="Corbeille"); return r
    botmod.pipeline.llm.triage = tri_info
    for i in range(3):
        mid=f"lk{i}"; store[mid]=msg(mid,"Promo LK <news@lk.fr>",f"Offre {i}"); st2.set_pending([mid]); await b.poll_once()
        pl=[p for p in st2.open_posts() if p["gmail_id"]==mid][0]
        if i==2:
            last_user=[c for c in calls if c["model"]==config.MODEL_TRIAGE and "news@lk.fr" in c["messages"][0]["content"]][-1]["messages"][0]["content"]
            assert "Décisions récentes de Victor" in last_user and "Corbeille" in last_user, last_user[:300]
        await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "trash", pl["n"], None)
    lt=svc("learning"); offer=[x for x in lt.sent if "Autonomie proposée" in x]; assert offer and "news@lk.fr" in offer[-1]
    om=lt.heads[max(lt.heads)]; k=int(om.view.children[0].custom_id.split(":")[2])
    intr=types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=om)
    await b.on_button(intr, "auto", k, None)
    assert st2.get("auto:news@lk.fr")=="Corbeille" and "Autonomie accordée" in om.content
    botmod.pipeline.llm.triage = tri_info
    store["lk9"]=msg("lk9","Promo LK <news@lk.fr>","Offre 9"); nb=len(ch.sent); st2.set_pending(["lk9"]); await b.poll_once()
    assert len(ch.sent)==nb and ("trash","lk9") in g.svc.log, "traité seul, sans post"
    # un mail sensible du même expéditeur repasse par Victor
    def tri_sens(*a, **kw):
        r = tri_info(*a, **kw); r["sensitive"]=True; return r
    botmod.pipeline.llm.triage = tri_sens
    store["lk10"]=msg("lk10","Promo LK <news@lk.fr>","Facture"); st2.set_pending(["lk10"]); await b.poll_once()
    assert len(ch.sent)==nb+1, "sensible : posté pour Victor"
    botmod.pipeline.llm.triage = real_triage
    # annulation depuis le bilan
    day=pipeline._today(); items=st2.filtered(day); kk=[i for i,x in enumerate(items,1) if x["mid"]=="lk9"][0]
    b.state.set("digest_last", json.dumps(items))
    fm=types.SimpleNamespace(content=f"annule {kk}", channel=ch, author=types.SimpleNamespace(id=42,bot=False))
    sent_ch=[]; orig=ch.send
    await b.on_filtered_command(fm)
    assert not st2.get("auto:news@lk.fr") and ("modify","lk9",{"addLabelIds":["INBOX","UNREAD"],"removeLabelIds":[]}) in g.svc.log
    print("autonomie OK")

    # brouillons : proposé vs envoyé → exemple réutilisé ; carnet de style validé → injecté
    st2.log_draft(900, "ami@ex.fr", "Test", proposed="Bonjour Jean,\n\nJe vous confirme.\n\nBonne journée,")
    st2.log_draft(900, "ami@ex.fr", "Test", sent="Salut Jean, c'est ok pour moi !")
    pairs=st2.draft_pairs("ami@ex.fr"); assert pairs and pairs[0]["sent"].startswith("Salut Jean")
    rid=st2.add_style_rule("Victor écrit court, sans formule d'ouverture avec ses amis.")
    st2.set_style_rule(rid, "active")
    store["m30"]=msg("m30","Ami <ami@ex.fr>","Dispo ?"); n0=len(calls); st2.set_pending(["m30"]); await b.poll_once()
    dc=[c for c in calls[n0:] if c["model"]==config.MODEL_DRAFT][0]["messages"][0]["content"]
    assert "Règles de style validées" in dc and "sans formule d'ouverture" in dc and "c'est ok pour moi" in dc
    # propositions de style (dimanche) avec validation
    for i in range(3):
        st2.log_draft(910+i, "a@ex.fr", f"S{i}", proposed="Bonjour,\n\nMerci beaucoup pour votre message.", sent="Merci !")
    botmod.llm.propose_style = lambda pairs, active: ["Victor remercie en un mot."]
    created_threads.clear()
    await b.propose_style_rules()
    th=svc("learning"); rule_view=th.views[-1]
    rk=int(rule_view.children[0].custom_id.split(":")[2])
    rm=th.heads[max(th.heads)]
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=rm), "rule", rk, None)
    assert any(r["text"]=="Victor remercie en un mot." for r in st2.style_rules())
    assert "Apprentissage" in learn.dashboard(st2)
    print("apprentissage du style OK")

    # « je me sens prêt » : envoi en 1 clic pour un contact
    for i in range(5):
        st2.log_draft(950+i, "fidele@ex.fr", f"Q{i}", proposed="Ok pour moi.", sent="Ok pour moi.")
    lt=svc("learning") if b.state.get("side:learning") else None
    await b.check_draft_readiness("fidele@ex.fr"); lt=svc("learning"); nb=len(lt.sent)
    assert "Je me sens prêt pour fidele@ex.fr" in lt.sent[-1], lt.sent[-1]
    await b.check_draft_readiness("fidele@ex.fr"); assert len(lt.sent)==nb, "pas de double proposition"
    om=lt.heads[max(lt.heads)]; k=int(om.view.children[0].custom_id.split(":")[2])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=om), "auto", k, None)
    assert st2.get("quick:fidele@ex.fr")=="1"
    store["m40"]=msg("m40","Fidèle <fidele@ex.fr>","Rapide"); st2.set_pending(["m40"]); await b.poll_once()
    p40=[p for p in st2.open_posts() if p["gmail_id"]=="m40"][0]
    ns=len([l for l in g.svc.log if l[0]=="draft.send"])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp()), "send", p40["n"], None)
    assert len([l for l in g.svc.log if l[0]=="draft.send"])==ns+1, "envoi en 1 clic"
    print("prêt : envoi en 1 clic OK")

    # « je me sens prêt » : agenda
    for _ in range(5): learn.record_cal_outcome(st2, True)
    await b.check_cal_readiness(); lt=svc("learning")
    assert "Je me sens prêt pour l'agenda" in lt.sent[-1]
    om=lt.heads[max(lt.heads)]; k=int(om.view.children[0].custom_id.split(":")[2])
    await b.on_button(types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=Resp(), message=om), "auto", k, None)
    assert st2.get("auto_cal")=="1"
    created.clear()
    botmod.pipeline.llm.triage = tri
    store["m41"]=msg("m41","Jean <jean@ex.fr>","Rdv"); st2.set_pending(["m41"]); await b.poll_once()
    botmod.pipeline.llm.triage = real_triage
    assert created and created[-1][1] is None, "ajouté seul, sans invité"
    rep=learn.progress_report(st2); assert "Tri" in rep and "Brouillons" in rep and "Agenda" in rep and "Restera toujours à toi" in rep
    print("prêt : agenda + rapport de progrès OK")
    tt=botmod.thread_title
    assert tt("Marc Durand","marc.durand@entreprise.example",subject="TR: Recherche d'alternance")=="MD - Recherche d'alternance"
    assert tt("Anne-Sophie Martin","as@martin.example",short="Photos Noël")=="ASM - Photos Noël"
    assert tt("SNCF Connect","noreply@sncf.fr",subject="Votre billet")=="SNCF Connect - Votre billet"
    assert tt("Marc Durand","d@x.fr","MD","CV Paul")=="MD - CV Paul"
    names=[t.name for t in ch.threads.values()]
    assert not set(names) & set(botmod.SERVICES.values()), names
    nf=botmod.needs_you
    assert not nf({"state":"info","draft_id":None,"invite":None,"event":None,"sensitive":False}), "simple info : pas de mention"
    assert nf({"state":"action"}) and nf({"state":"info","draft_id":"d1"}) and nf({"state":"info","invite":{"x":1}})
    assert nf({"state":"info","sensitive":True}) and nf({"state":"suspect"}) and nf({"state":"info","event":{"t":1}})
    print("noms des fils + plus de fils de service + mentions utiles OK")
    # nettoyage des messages de service : lus → retirés après CLEANUP_HOURS ; proposition sans réponse → gardée
    b.state.set("svc_msgs", json.dumps([{"id":"1","at":0,"key":"report","view":False},
                                        {"id":"2","at":0,"key":"learning","view":True},
                                        {"id":"3","at":0,"key":"learning","view":True,"answered":True},
                                        {"id":"4","at":int(time.time()),"key":"briefing","view":True},
                                        {"id":"5","at":1000,"key":"report","view":False},
                                        {"id":"6","at":0,"key":"briefing","view":True}]))
    gone=[]
    class PMs:
        def __init__(self, i): self.i=i
        async def delete(self): gone.append(self.i)
    ch.get_partial_message=lambda i: PMs(i)
    await b.cleanup_service_messages(ch)
    assert gone==[1,3,6] and [m["id"] for m in json.loads(b.state.get("svc_msgs"))]==["2","4","5"], gone  # dernier bilan gardé
    assert [m["id"] for m in b.waiting_offers()]==["2"]
    print("nettoyage des messages de service OK")
    # salon nettoyé à la main : les mails dont le message a disparu sont clos, sans action Gmail
    opened=[p for p in st2.open_posts()]; assert opened
    nlog=len(g.svc.log)
    for p in opened: ch.msgs.pop(int(p["discord_id"]), None)
    for p in opened: await b.refresh(p["n"])
    assert not st2.open_posts() and len(g.svc.log)==nlog, "clos sans toucher à Gmail"
    print("salon nettoyé à la main OK")
    # anciens fils de service supprimés une seule fois ; sans le droit, seulement archivés
    old=await ch.create_thread("⏳ Rappels & relances"); b.state.set("side:reminders", str(old.id))
    stuck=await ch.create_thread("💰 Coûts"); b.state.set("side:costs", str(stuck.id))
    async def refuse(): raise botmod.discord.Forbidden(types.SimpleNamespace(status=403, reason="no"), "x")
    stuck.delete=refuse
    b.state.set("side_purged",""); nth=len(ch.threads)
    b.buttons_added=False; await b.on_ready()
    assert getattr(old,"deleted",False) and not b.state.get("side:reminders") and stuck.archived and len(ch.threads)==nth
    old.deleted=False; b.buttons_added=False; await b.on_ready(); assert not old.deleted, "fait une seule fois"
    # anciens messages du bot (alertes, lignes « a commencé un fil ») retirés ; cartes, propositions et tes messages gardés
    from datetime import datetime as _dt, timezone as _tz
    me=types.SimpleNamespace(id=555)
    class HM:
        def __init__(s, i, author, age_h, pinned=False): s.id=i; s.author=types.SimpleNamespace(id=author); s.created_at=_dt.fromtimestamp(time.time()-age_h*3600, _tz.utc); s.pinned=pinned; s.deleted=False
        async def delete(s): s.deleted=True
    card=st2.post_by_number(1); waiting=b.waiting_offers()
    hist=[HM(1,555,48), HM(2,555,1), HM(3,42,48), HM(4,555,48,True), HM(int(card["discord_id"]),555,48)]
    if waiting: hist.append(HM(int(waiting[0]["id"]),555,48))
    async def history(limit=200):
        for m in hist: yield m
    ch.history=history
    type(b).user=property(lambda s: me)
    n=await b.sweep_channel(ch)
    assert [m.id for m in hist if m.deleted]==[1] and n==1, [m.id for m in hist if m.deleted]
    del type(b).user
    print("anciens fils et vieux messages supprimés OK")
    pipeline.next_batch = pipeline_next
asyncio.run(scenario())
print("bot OK")
