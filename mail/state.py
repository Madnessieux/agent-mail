"""Mémoire SQLite : historyId Gmail, mails traités, file d'attente et messages Discord."""

import json
import sqlite3
import time
from pathlib import Path


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS processed (
                message_id TEXT PRIMARY KEY, processed_at INTEGER, decision TEXT, reason TEXT);
            CREATE TABLE IF NOT EXISTS posts (
                n INTEGER PRIMARY KEY,
                discord_id TEXT UNIQUE,
                gmail_id TEXT,
                thread_id TEXT,
                sender TEXT,
                sender_name TEXT,
                subject TEXT,
                state TEXT,
                advice TEXT,
                summary TEXT,
                advice_reason TEXT,
                reply_hint TEXT,
                sensitive INTEGER,
                folders TEXT,
                draft_id TEXT,
                draft_msg_id TEXT,
                tu INTEGER,
                status TEXT,
                note TEXT,
                created_at INTEGER);
            CREATE TABLE IF NOT EXISTS decisions (
                n INTEGER, sender TEXT, domain TEXT, advice TEXT, action TEXT, state TEXT,
                sensitive INTEGER, auto INTEGER DEFAULT 0, ts INTEGER);
            CREATE TABLE IF NOT EXISTS drafts_log (
                n INTEGER PRIMARY KEY, sender TEXT, subject TEXT, proposed TEXT, sent TEXT,
                instructions TEXT, ts INTEGER);
            CREATE TABLE IF NOT EXISTS style_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, status TEXT, created INTEGER);
            """
        )
        cols = [r["name"] for r in self.db.execute("PRAGMA table_info(decisions)").fetchall()]
        if "kind" not in cols:  # migration : type de mail (livraison, facture…)
            self.db.execute("ALTER TABLE decisions ADD COLUMN kind TEXT DEFAULT ''")
        self.db.commit()

    # --- clés simples ---
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self.db.commit()

    def get_history_id(self) -> str | None:
        return self.get("history_id")

    def set_history_id(self, history_id: str) -> None:
        self.set("history_id", history_id)

    def get_pending(self) -> list[str]:
        return [i for i in (self.get("pending") or "").split(",") if i]

    def set_pending(self, ids: list[str]) -> None:
        self.set("pending", ",".join(ids))

    # --- dédoublonnage ---
    def is_processed(self, message_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM processed WHERE message_id = ?", (message_id,)).fetchone() is not None

    def mark_processed(self, message_id: str, decision: str, reason: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO processed (message_id, processed_at, decision, reason) VALUES (?, ?, ?, ?)",
            (message_id, int(time.time()), decision, reason),
        )
        self.db.commit()

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM processed").fetchone()[0]

    # --- messages Discord (un par mail retenu) ---
    def next_number(self) -> int:
        n = int(self.get("seq", "0")) + 1
        self.set("seq", str(n))
        return n

    def add_post(self, **p) -> None:
        p.setdefault("created_at", int(time.time()))
        p.setdefault("status", "pending")
        p["folders"] = json.dumps(p.get("folders") or [], ensure_ascii=False)
        cols = ", ".join(p)
        marks = ", ".join("?" for _ in p)
        self.db.execute(f"INSERT INTO posts ({cols}) VALUES ({marks})", tuple(p.values()))
        self.db.commit()

    def update_post(self, n: int, **fields) -> None:
        if "folders" in fields:
            fields["folders"] = json.dumps(fields["folders"], ensure_ascii=False)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE posts SET {sets} WHERE n = ?", (*fields.values(), n))
        self.db.commit()

    def _post(self, row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["folders"] = json.loads(d.get("folders") or "[]")
        return d

    def post_by_discord(self, discord_id: int | str) -> dict | None:
        return self._post(self.db.execute("SELECT * FROM posts WHERE discord_id = ?", (str(discord_id),)).fetchone())

    def post_by_number(self, n: int) -> dict | None:
        return self._post(self.db.execute("SELECT * FROM posts WHERE n = ?", (n,)).fetchone())

    def keys_with_prefix(self, prefix: str) -> list[str]:
        rows = self.db.execute("SELECT key FROM kv WHERE key LIKE ? AND value != ''", (prefix + "%",)).fetchall()
        return [r["key"][len(prefix):] for r in rows]

    # --- apprentissage : décisions de tri ---
    def record_decision(self, n: int, sender: str, advice: str, action: str, state: str, sensitive: bool,
                        auto: bool = False, kind: str = "") -> None:
        self.db.execute("INSERT INTO decisions (n, sender, domain, advice, action, state, sensitive, auto, ts, kind) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (n, sender.lower(), sender.lower().split("@")[-1], advice, action, state, int(sensitive),
                         int(auto), int(time.time()), kind or ""))
        self.db.commit()

    def decisions_for_kind(self, kind: str, limit: int = 50) -> list[dict]:
        rows = self.db.execute("SELECT * FROM decisions WHERE kind = ? ORDER BY ts DESC, rowid DESC LIMIT ?", (kind, limit)).fetchall()
        return [dict(r) for r in rows]

    def decisions_for_folder(self, label: str, limit: int = 50) -> list[dict]:
        """Décisions où l'agent proposait ce rangement, ou où tu l'as choisi (les plus récentes d'abord)."""
        rows = self.db.execute("SELECT * FROM decisions WHERE advice = ? OR action = ? ORDER BY ts DESC, rowid DESC LIMIT ?",
                               (label, label, limit)).fetchall()
        return [dict(r) for r in rows]

    def decisions_for(self, sender: str, limit: int = 10) -> list[dict]:
        # rowid départage les décisions prises dans la même seconde : la plus récente d'abord.
        rows = self.db.execute("SELECT * FROM decisions WHERE sender = ? ORDER BY ts DESC, rowid DESC LIMIT ?",
                               (sender.lower(), limit)).fetchall()
        return [dict(r) for r in rows]

    def decisions_since(self, since: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM decisions WHERE ts >= ?", (since,)).fetchall()]

    # --- apprentissage : brouillons proposés / réellement envoyés ---
    def log_draft(self, n: int, sender: str, subject: str, proposed: str | None = None, sent: str | None = None,
                  instruction: str | None = None) -> None:
        row = self.db.execute("SELECT * FROM drafts_log WHERE n = ?", (n,)).fetchone()
        if row is None:
            self.db.execute("INSERT INTO drafts_log VALUES (?,?,?,?,?,?,?)",
                            (n, sender.lower(), subject, proposed, sent, json.dumps([instruction] if instruction else []),
                             int(time.time())))
        else:
            ins = json.loads(row["instructions"] or "[]") + ([instruction] if instruction else [])
            self.db.execute("UPDATE drafts_log SET proposed = COALESCE(proposed, ?), sent = COALESCE(?, sent), "
                            "instructions = ?, ts = ? WHERE n = ?",
                            (proposed, sent, json.dumps(ins, ensure_ascii=False), int(time.time()), n))
        self.db.commit()

    def draft_pairs(self, sender: str | None = None, limit: int = 3, since: int = 0) -> list[dict]:
        q = "SELECT * FROM drafts_log WHERE sent IS NOT NULL AND proposed IS NOT NULL AND ts >= ?"
        args: list = [since]
        if sender:
            q += " AND sender = ?"
            args.append(sender.lower())
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.db.execute(q, args).fetchall()]

    # --- carnet de style ---
    def add_style_rule(self, text: str) -> int:
        cur = self.db.execute("INSERT INTO style_rules (text, status, created) VALUES (?, 'proposed', ?)",
                              (text, int(time.time())))
        self.db.commit()
        return cur.lastrowid

    def set_style_rule(self, rid: int, status: str) -> dict | None:
        self.db.execute("UPDATE style_rules SET status = ? WHERE id = ?", (status, rid))
        self.db.commit()
        r = self.db.execute("SELECT * FROM style_rules WHERE id = ?", (rid,)).fetchone()
        return dict(r) if r else None

    def style_rules(self, status: str = "active") -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM style_rules WHERE status = ? ORDER BY id",
                                                 (status,)).fetchall()]

    # --- règles « toujours bloquer / toujours retenir » ajoutées depuis Discord ---
    def rules(self, kind: str) -> list[str]:
        return json.loads(self.get(f"rules:{kind}") or "[]")

    def add_rule(self, kind: str, entry: str) -> None:
        entry = entry.strip().lower()
        other = "keep" if kind == "block" else "block"
        self.set(f"rules:{other}", json.dumps([e for e in self.rules(other) if e != entry]))
        cur = self.rules(kind)
        if entry not in cur:
            self.set(f"rules:{kind}", json.dumps(cur + [entry]))

    def remove_rule(self, kind: str, entry: str) -> None:
        self.set(f"rules:{kind}", json.dumps([e for e in self.rules(kind) if e != entry.strip().lower()]))

    # --- journal des mails écartés (pour le contrôle quotidien) ---
    def log_filtered(self, day: str, item: dict) -> None:
        cur = json.loads(self.get(f"filtered:{day}") or "[]")
        if len(cur) < 300 and all(x["mid"] != item["mid"] for x in cur):
            self.set(f"filtered:{day}", json.dumps(cur + [item], ensure_ascii=False))

    def filtered(self, day: str) -> list[dict]:
        return json.loads(self.get(f"filtered:{day}") or "[]")

    def done_posts(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM posts WHERE status = 'done' ORDER BY n").fetchall()
        return [self._post(r) for r in rows]

    def open_posts(self, max_age_days: int = 7) -> list[dict]:
        since = int(time.time()) - max_age_days * 86400
        rows = self.db.execute(
            "SELECT * FROM posts WHERE status != 'done' AND created_at >= ? ORDER BY n", (since,)
        ).fetchall()
        return [self._post(r) for r in rows]
