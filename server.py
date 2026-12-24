"""Servidor local do MVP ChatInstagram (somente dados de demonstração)."""

from __future__ import annotations

import json
import hashlib
import html
import hmac
import os
import secrets
import sqlite3
import time
import base64
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from draft_provider import (
    SUGGESTION_CATEGORIES,
    active_provider_name,
    ai_available,
    classify_message,
    generate_ai_reply,
    load_templates,
    normalize_text,
    suggest_local_reply,
)
from anthropic_drafts import DraftGenerationError
from direct_priority import PRIORITY_ORDER, direct_priority, message_time
from project_settings import load_settings, save_settings

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "chatinstagram.sqlite3"
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
API_VERSION = os.environ.get("META_API_VERSION", "v27.0")
OAUTH_STATES = {}
DEMO_ITEMS = [
    {"id": "demo-1", "kind": "comment", "username": "@lauraalves", "initials": "LA", "text": "Você merece todo esse carinho! 😍", "draft": "Aah muito obrigada 😍😍", "post": "um pouquinho dos bastidores de hoje ✨", "age": "há 18 min"},
    {"id": "demo-2", "kind": "dm", "username": "@biafernandes", "initials": "BF", "text": "Oi, queria dizer que seu conteúdo me inspira muito! Obrigada por compartilhar 💕", "draft": "O prazer é meu! Muito obrigada por acreditar em mim!❤️", "post": "", "age": "há 7 h", "urgent": True},
    {"id": "demo-3", "kind": "comment", "username": "@mari_clara", "initials": "MC", "text": "Ficou perfeito em você!!", "draft": "Fiquei Feliz que foiiii!!❤️❤️", "post": "look do dia — amei essa combinação 🤍", "age": "há 1 h"},
    {"id": "demo-4", "kind": "dm", "username": "@juhsilva", "initials": "JS", "text": "Adorei a dica do vídeo! Vou testar hoje 😍", "draft": "obrigadaaaa 😍", "post": "", "age": "há 2 h"},
]


def connect_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS queue (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, username TEXT NOT NULL,
        initials TEXT NOT NULL, text TEXT NOT NULL, draft TEXT NOT NULL,
        post TEXT NOT NULL DEFAULT '', age TEXT NOT NULL DEFAULT '',
        urgent INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
        updated_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'demo',
        external_id TEXT NOT NULL DEFAULT '', sender_id TEXT NOT NULL DEFAULT '',
        received_at REAL, time_source TEXT NOT NULL DEFAULT 'unknown'
    )""")
    queue_columns = {row["name"] for row in db.execute("PRAGMA table_info(queue)")}
    for column, declaration in (
        ("source", "TEXT NOT NULL DEFAULT 'demo'"),
        ("external_id", "TEXT NOT NULL DEFAULT ''"),
        ("sender_id", "TEXT NOT NULL DEFAULT ''"),
        ("received_at", "REAL"),
        ("time_source", "TEXT NOT NULL DEFAULT 'unknown'"),
    ):
        if column not in queue_columns:
            db.execute(f"ALTER TABLE queue ADD COLUMN {column} {declaration}")
    db.execute("""CREATE TABLE IF NOT EXISTS meta_connection (
        id INTEGER PRIMARY KEY CHECK (id = 1), access_token TEXT NOT NULL,
        client_business_id TEXT NOT NULL DEFAULT '', instagram_account_id TEXT NOT NULL DEFAULT '',
        instagram_username TEXT NOT NULL DEFAULT '', connected_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS response_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, queue_id TEXT NOT NULL,
        kind TEXT NOT NULL, username TEXT NOT NULL, message_text TEXT NOT NULL,
        reply_text TEXT NOT NULL, source TEXT NOT NULL, outcome TEXT NOT NULL,
        created_at TEXT NOT NULL, imported INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS history_queue_idx ON response_history(queue_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS direct_activity (
        source TEXT NOT NULL, event_id TEXT NOT NULL, sender_id TEXT NOT NULL,
        received_at REAL NOT NULL, time_source TEXT NOT NULL,
        PRIMARY KEY (source,event_id)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS direct_activity_sender_idx ON direct_activity(source,sender_id,received_at)")
    db.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS project_settings (
        id INTEGER PRIMARY KEY CHECK (id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    if not db.execute("SELECT 1 FROM app_migrations WHERE name='response_history_seed'").fetchone():
        with db:
            db.execute("""INSERT INTO response_history
                (queue_id,kind,username,message_text,reply_text,source,outcome,created_at,imported)
                SELECT id,kind,username,text,draft,source,status,updated_at,1 FROM queue
                WHERE status IN ('sent','approved_local','rejected','send_unknown','sending')
                AND NOT EXISTS (SELECT 1 FROM response_history h WHERE h.queue_id=queue.id)
            """)
            db.execute("INSERT OR IGNORE INTO app_migrations (name) VALUES ('response_history_seed')")
    if db.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 0:
        now = datetime.now().astimezone().isoformat()
        db.executemany(
            "INSERT INTO queue (id,kind,username,initials,text,draft,post,age,urgent,status,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(x["id"], x["kind"], x["username"], x["initials"], x["text"], x["draft"], x["post"], x["age"], int(x.get("urgent", False)), "pending", now) for x in DEMO_ITEMS],
        )
        db.commit()
    # Apenas os exemplos fictícios têm horários simulados para demonstrar a prioridade.
    demo_rows = db.execute("""SELECT id,updated_at FROM queue
        WHERE source='demo' AND kind='dm' AND id IN ('demo-2','demo-4') AND received_at IS NULL""").fetchall()
    if demo_rows:
        demo_ages = {"demo-2": 23 * 3600, "demo-4": 8 * 3600}
        for row in demo_rows:
            try:
                received_at = datetime.fromisoformat(row["updated_at"]).timestamp() - demo_ages[row["id"]]
            except (ValueError, OverflowError):
                continue
            db.execute("UPDATE queue SET received_at=?, time_source='demo' WHERE id=?", (received_at, row["id"]))
        db.commit()
    return db


def record_response_history(db, item, outcome, draft, created_at):
    """Guarda uma cópia da revisão ou tentativa de envio."""
    cursor = db.execute("""INSERT INTO response_history
        (queue_id,kind,username,message_text,reply_text,source,outcome,created_at)
        VALUES (?,?,?,?,?,?,?,?)""",
        (item["id"], item["kind"], item["username"], item["text"], draft,
         item["source"], outcome, created_at))
    return cursor.lastrowid


def finish_send(db, item_id, history_id, queue_status, outcome):
    """Atualiza o resultado da tentativa junto com o estado da fila."""
    now = datetime.now().astimezone().isoformat()
    db.execute("UPDATE queue SET status=?, updated_at=? WHERE id=? AND status='sending'",
               (queue_status, now, item_id))
    db.execute("UPDATE response_history SET outcome=? WHERE id=?", (outcome, history_id))


def load_local_env():
    """Loads ignored .env values for local development; OS variables win."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def graph_get(path, access_token, fields=None):
    params = {"access_token": access_token}
    if fields:
        params["fields"] = fields
    query = urllib.parse.urlencode(params)
    url = f"https://graph.facebook.com/{API_VERSION}/{path}?{query}"
    with urllib.request.urlopen(url, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def graph_post(path, access_token, params=None):
    """Sends a form-encoded POST to the Graph API without putting tokens in URLs."""
    data = dict(params or {})
    data["access_token"] = access_token
    url = f"https://graph.facebook.com/{API_VERSION}/{path.lstrip('/')}"
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(data).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def send_instagram_reply(item, message):
    """Sends an approved reply for a real Instagram event; demo items are never sent."""
    if item["source"] != "instagram":
        raise ValueError("Este item não veio do Instagram.")
    with connect_db() as db:
        connection = db.execute("SELECT access_token, instagram_account_id FROM meta_connection WHERE id=1").fetchone()
    if not connection or not connection["access_token"] or not connection["instagram_account_id"]:
        raise ValueError("Conecte novamente a conta do Instagram antes de enviar respostas.")

    if item["kind"] == "comment":
        if not item["external_id"]:
            raise ValueError("Não encontrei o ID do comentário para responder.")
        return graph_post(
            f"{item['external_id']}/replies",
            connection["access_token"],
            {"message": message},
        )
    if item["kind"] == "dm":
        if not item["sender_id"]:
            raise ValueError("Não encontrei o ID da pessoa no Direct para responder.")
        return graph_post(
            f"{connection['instagram_account_id']}/messages",
            connection["access_token"],
            {
                "recipient": json.dumps({"id": item["sender_id"]}),
                "message": json.dumps({"text": message}, ensure_ascii=False),
                "messaging_type": "RESPONSE",
            },
        )
    raise ValueError("Tipo de mensagem do Instagram não reconhecido.")


def connection_summary(db):
    """Resume o vínculo salvo para exibição no painel."""
    row = db.execute("""SELECT
        CASE WHEN COALESCE(instagram_account_id,'')<>'' THEN 1 ELSE 0 END AS linked,
        instagram_username, connected_at FROM meta_connection WHERE id=1""").fetchone()
    if row is None:
        return {"status": "disconnected", "username": "", "connected_at": ""}
    return {
        "status": "linked" if row["linked"] else "incomplete",
        "username": row["instagram_username"] or "",
        "connected_at": row["connected_at"] or "",
    }


def public_queue_item(row, *, inbound=None, now=None, direct_settings=None):
    """Hides Instagram IDs used by the server to send replies from the browser API."""
    item = dict(row)
    item.pop("external_id", None)
    item.pop("sender_id", None)
    received_at = item.pop("received_at", None)
    time_source = item.pop("time_source", "unknown")
    if item["kind"] == "dm":
        if inbound is not None:
            received_at, time_source = inbound
        item["direct_priority"] = direct_priority(received_at, time_source, now=now, **(direct_settings or {}))
    else:
        item["direct_priority"] = None
    item["category"] = classify_message(item["text"])
    item["manual_only"] = item["category"] not in SUGGESTION_CATEGORIES
    return item


def record_direct_activity(db, *, source, event_id, sender_id, event_time):
    """Registra também mensagens sem texto para acompanhar a última interação."""
    if not event_id or not sender_id:
        return
    now = time.time()
    timestamp = message_time(event_time, now=now)
    time_source = "meta" if timestamp is not None and source == "instagram" else "received"
    received_at = timestamp if timestamp is not None else now
    if timestamp is None:
        prefix = "ig" if source == "instagram" else "demo"
        previous = db.execute("SELECT received_at,time_source FROM queue WHERE id=?",
                              (f"{prefix}-dm-{event_id}",)).fetchone()
        if previous:
            if previous["received_at"] is None:
                return  # Um reenvio antigo não deve abrir uma janela nova.
            received_at, time_source = previous["received_at"], previous["time_source"]
    inserted = db.execute("""INSERT OR IGNORE INTO direct_activity
        (source,event_id,sender_id,received_at,time_source) VALUES (?,?,?,?,?)""",
        (source, str(event_id), str(sender_id), received_at, time_source))
    if inserted.rowcount == 0 and time_source == "meta":
        db.execute("""UPDATE direct_activity SET received_at=?,time_source='meta'
            WHERE source=? AND event_id=? AND time_source<>'meta'""",
            (received_at, source, str(event_id)))


def queue_with_priorities(rows, activity=(), direct_settings=None):
    """Usa a última mensagem recebida de cada conversa para calcular o prazo."""
    latest = {}
    for row in rows:
        if row["kind"] == "dm" and row["sender_id"] and row["received_at"] is not None:
            key = (row["source"], row["sender_id"])
            current = latest.get(key)
            if current is None or row["received_at"] > current[0]:
                latest[key] = (row["received_at"], row["time_source"])
    for row in activity:
        key = (row["source"], row["sender_id"])
        current = latest.get(key)
        if current is None or row["received_at"] > current[0]:
            latest[key] = (row["received_at"], row["time_source"])
    now = time.time()
    items = []
    for row in rows:
        inbound = latest.get((row["source"], row["sender_id"])) if row["kind"] == "dm" and row["sender_id"] else None
        items.append(public_queue_item(row, inbound=inbound, now=now, direct_settings=direct_settings))

    def order(item):
        if item["status"] == "pending":
            priority = item["direct_priority"]
            if priority:
                remaining = priority["remaining_seconds"]
                return (0, PRIORITY_ORDER[priority["level"]], remaining if remaining is not None else 0)
            return (0, 5, 0)
        return (1 if item["status"] == "send_unknown" else 2, 0, 0)

    return sorted(items, key=order)


def insert_event(db, *, event_id, kind, username, text, post="", age="agora", external_id="", sender_id="", event_time=None, source="instagram"):
    if not event_id or not text.strip():
        return False
    stable_id = f"{'ig' if source == 'instagram' else 'demo'}-{kind}-{event_id}"
    initials = "".join(part[:1] for part in username.lstrip("@").split(".")[:2]).upper()[:2] or "IG"
    now = time.time()
    event_timestamp = message_time(event_time, now=now)
    received_at = event_timestamp if event_timestamp is not None else now
    time_source = "meta" if event_timestamp is not None and source == "instagram" else "received"
    inserted = db.execute(
        "INSERT OR IGNORE INTO queue (id,kind,username,initials,text,draft,post,age,urgent,status,updated_at,source,external_id,sender_id,received_at,time_source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (stable_id, kind, username if username.startswith("@") else "@" + username, initials, text, suggest_local_reply(text=text, kind=kind, event_id=stable_id, templates=load_settings(db)["templates"]), post, age, 0, "pending", datetime.now().astimezone().isoformat(), source, str(external_id or event_id), str(sender_id or ""), received_at, time_source),
    )
    if inserted.rowcount == 0 and time_source == "meta":
        db.execute("UPDATE queue SET received_at=?, time_source='meta' WHERE id=? AND time_source<>'meta'",
                   (received_at, stable_id))
    return inserted.rowcount > 0


def ingest_webhook(payload, *, source="instagram"):
    """Converte eventos Meta de comentários/mensagens em itens únicos na fila."""
    added = 0
    with connect_db() as db:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                field = change.get("field")
                value = change.get("value") or {}
                if field in ("comments", "live_comments"):
                    author = value.get("from") or {}
                    text = value.get("text") or ""
                    comment_id = value.get("id") or value.get("comment_id")
                    if comment_id and text and not value.get("is_self"):
                        added += insert_event(
                            db, event_id=comment_id, kind="comment",
                            username=author.get("username") or "seguidor", text=text,
                            post=str((value.get("media") or {}).get("id", "")),
                            external_id=comment_id, sender_id=author.get("id", ""),
                            event_time=value.get("timestamp"), source=source,
                        )
                elif field == "messages":
                    msg = value.get("message") or {}
                    sender = value.get("sender") or value.get("from") or {}
                    text = msg.get("text") or ""
                    msg_id = msg.get("mid") or value.get("mid")
                    if msg_id and not msg.get("is_echo") and not msg.get("is_self") and not value.get("is_self"):
                        record_direct_activity(db, source=source, event_id=msg_id,
                                               sender_id=sender.get("id"), event_time=value.get("timestamp"))
                    if msg_id and text and not msg.get("is_echo") and not msg.get("is_self") and not value.get("is_self"):
                        added += insert_event(
                            db, event_id=msg_id, kind="dm",
                            username=sender.get("username") or "pessoa no Direct", text=text,
                            external_id=msg_id, sender_id=sender.get("id", ""),
                            event_time=value.get("timestamp"), source=source,
                        )
            for event in entry.get("messaging", []):
                msg = event.get("message") or {}
                sender = event.get("sender") or {}
                text = msg.get("text") or ""
                msg_id = msg.get("mid")
                if msg_id and not msg.get("is_echo") and not msg.get("is_self") and not event.get("is_self"):
                    record_direct_activity(db, source=source, event_id=msg_id,
                                           sender_id=sender.get("id"), event_time=event.get("timestamp"))
                if msg_id and text and not msg.get("is_echo") and not msg.get("is_self") and not event.get("is_self"):
                    added += insert_event(
                        db, event_id=msg_id, kind="dm",
                        username=sender.get("username") or "pessoa no Direct", text=text,
                        external_id=msg_id, sender_id=sender.get("id", ""),
                        event_time=event.get("timestamp"), source=source,
                    )
        db.commit()
    return added


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_page(self, title, message, status=200):
        body = ("<!doctype html><html lang='pt-BR'><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width'><title>ChatInstagram</title>"
                "<body style='font:16px system-ui;max-width:680px;margin:12vh auto;padding:24px;color:#302a29'>"
                f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
                "<p>Você pode fechar esta aba e voltar ao painel do ChatInstagram.</p></body></html>").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def require_admin(self):
        if os.environ.get("APP_PUBLIC", "0") != "1":
            return True
        expected_user = os.environ.get("ADMIN_USER", "")
        expected_password = os.environ.get("ADMIN_PASSWORD", "")
        if not expected_user or not expected_password:
            self.send_page("Painel protegido", "Antes de expor o app por um túnel, configure ADMIN_USER e ADMIN_PASSWORD no .env local.", 503)
            return False
        supplied = self.headers.get("Authorization", "")
        try:
            scheme, encoded = supplied.split(" ", 1)
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8") if scheme.lower() == "basic" else ""
        except (ValueError, UnicodeDecodeError):
            decoded = ""
        if not hmac.compare_digest(decoded, f"{expected_user}:{expected_password}"):
            body = b"Autenticacao requerida"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="ChatInstagram Admin", charset="UTF-8"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path not in ("/webhooks/instagram", "/auth/unified/start", "/auth/unified/callback") and not self.require_admin():
            return
        if path == "/webhooks/instagram":
            params = parse_qs(parsed.query)
            mode = params.get("hub.mode", [""])[0]
            token = params.get("hub.verify_token", [""])[0]
            challenge = params.get("hub.challenge", [""])[0]
            verify_token = os.environ.get("INSTAGRAM_WEBHOOK_VERIFY_TOKEN", "")
            if mode == "subscribe" and verify_token and hmac.compare_digest(token, verify_token):
                body = challenge.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(403, "Token de verificação inválido ou não configurado")
            return
        if path == "/auth/unified/start":
            app_id = os.environ.get("META_APP_ID", "")
            config_id = os.environ.get("META_CONFIG_ID", "")
            redirect_uri = os.environ.get("META_REDIRECT_URI", "")
            if not all((app_id, config_id, redirect_uri)):
                self.send_page("Falta configurar o Login unificado", "Preencha META_APP_ID, META_CONFIG_ID e META_REDIRECT_URI no arquivo .env local e reinicie o servidor.", 503)
                return
            state = secrets.token_urlsafe(32)
            OAUTH_STATES[state] = time.time() + 600
            query = urllib.parse.urlencode({"client_id": app_id, "config_id": config_id, "redirect_uri": redirect_uri, "response_type": "code", "state": state, "prompt": "login"})
            self.send_response(302)
            self.send_header("Location", f"https://www.facebook.com/dialog/oauth?{query}")
            self.send_header("Set-Cookie", f"oauth_state={state}; HttpOnly; Secure; SameSite=Lax; Max-Age=600; Path=/auth/unified/callback")
            self.end_headers()
            return
        if path == "/auth/unified/callback":
            params = parse_qs(parsed.query)
            if params.get("error"):
                self.send_page("Conexão cancelada", "O login foi cancelado ou não foi autorizado.", 400)
                return
            state = params.get("state", [""])[0]
            cookie = self.headers.get("Cookie", "")
            cookie_state = next((part.partition("=")[2] for part in cookie.split(";") if part.strip().startswith("oauth_state=")), "")
            expiry = OAUTH_STATES.pop(state, 0)
            for old_state, old_expiry in list(OAUTH_STATES.items()):
                if old_expiry < time.time():
                    OAUTH_STATES.pop(old_state, None)
            if not state or not cookie_state or not hmac.compare_digest(state, cookie_state) or expiry < time.time():
                self.send_page("Não foi possível validar o login", "O código de segurança expirou ou não corresponde a esta sessão. Tente conectar de novo.", 400)
                return
            code = params.get("code", [""])[0]
            app_id = os.environ.get("META_APP_ID", "")
            app_secret = os.environ.get("META_APP_SECRET", "")
            redirect_uri = os.environ.get("META_REDIRECT_URI", "")
            if not code or not app_id or not app_secret or not redirect_uri:
                self.send_page("Login incompleto", "A Meta não retornou um código ou falta configurar App ID, App Secret e Redirect URL no arquivo .env do servidor.", 400)
                return
            stage = "troca do código OAuth"
            try:
                token_url = "https://graph.facebook.com/" + API_VERSION + "/oauth/access_token?" + urllib.parse.urlencode({"client_id": app_id, "client_secret": app_secret, "code": code, "redirect_uri": redirect_uri})
                with urllib.request.urlopen(token_url, timeout=20) as response:
                    token_data = json.loads(response.read().decode("utf-8"))
                access_token = token_data["access_token"]
                stage = "leitura das contas autorizadas"
                business = graph_get("me", access_token, "client_business_id")
                accounts = graph_get("me/assigned_instagram_accounts", access_token, "id,username").get("data", [])
                account = accounts[0] if accounts else {}
                with connect_db() as db:
                    db.execute("INSERT OR REPLACE INTO meta_connection (id,access_token,client_business_id,instagram_account_id,instagram_username,connected_at) VALUES (1,?,?,?,?,?)", (access_token, str(business.get("client_business_id", "")), str(account.get("id", "")), str(account.get("username", "")), datetime.now().astimezone().isoformat()))
                    db.commit()
                username = account.get("username") or "conta autorizada"
                account_id = str(account.get("id", ""))
                subscribed = False
                subscription_note = ""
                if account_id:
                    try:
                        subscription = graph_post(
                            f"{account_id}/subscribed_apps",
                            access_token,
                            {"subscribed_fields": "comments,messages"},
                        )
                        subscribed = subscription.get("success") is True
                        if not subscribed:
                            subscription_note = "A Meta não confirmou a inscrição da conta nos webhooks."
                    except urllib.error.HTTPError as exc:
                        try:
                            error_payload = json.loads(exc.read().decode("utf-8"))
                            api_error = error_payload.get("error", {})
                            detail = str(api_error.get("message", "erro retornado pela Meta"))[:300]
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            detail = "resposta de erro não reconhecida"
                        subscription_note = f"Não foi possível inscrever a conta nos webhooks (HTTP {exc.code}: {detail})."
                        print(f"Falha na inscrição nos webhooks: HTTP {exc.code}; {detail}")
                    except (urllib.error.URLError, json.JSONDecodeError) as exc:
                        subscription_note = "A conta foi conectada, mas houve uma falha de rede ao inscrevê-la nos webhooks."
                        print(f"Falha na inscrição nos webhooks: {type(exc).__name__}")
                else:
                    subscription_note = "A Meta não retornou o ID da conta Instagram; a inscrição nos webhooks ficou pendente."

                if subscribed:
                    message = (f"A autorização foi concluída para @{username} e a conta foi inscrita para receber comentários e mensagens. "
                               "A credencial foi guardada no servidor local. As respostas só são enviadas quando o administrador aprova cada item.")
                else:
                    message = (f"A autorização foi concluída para @{username}, e a credencial foi guardada no servidor local. "
                               f"{subscription_note} Os eventos reais podem não chegar até a inscrição ser concluída. "
                               "Quando a integração estiver pronta, respostas serão enviadas somente após aprovação do administrador.")
                self.send_page("Instagram conectado" if subscribed else "Instagram conectado; inscrição pendente", message)
            except urllib.error.HTTPError as exc:
                try:
                    error_payload = json.loads(exc.read().decode("utf-8"))
                    api_error = error_payload.get("error", {})
                    detail = str(api_error.get("message", "Erro retornado pela Meta"))[:500]
                    error_type = str(api_error.get("type", ""))[:100]
                    error_code = api_error.get("code", "")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    detail, error_type, error_code = "Resposta de erro não reconhecida", "", ""
                # Intentionally omit the OAuth code, access token, App Secret and request URL.
                print(f"Falha OAuth na {stage}: HTTP {exc.code}; {error_type} {error_code}; {detail}")
                self.send_page("Não consegui concluir a conexão", f"A Meta recusou a {stage} (HTTP {exc.code}). Detalhe: {detail}. Confira as configurações e inicie um novo login.", 502)
            except (urllib.error.URLError, KeyError, json.JSONDecodeError) as exc:
                print(f"Falha OAuth na {stage}: {type(exc).__name__}")
                self.send_page("Não consegui concluir a conexão", f"Falha de rede ou resposta inesperada durante a {stage}. Confira a conexão e inicie um novo login.", 502)
            return
        if path == "/api/history":
            params = parse_qs(parsed.query)
            outcome = params.get("status", ["all"])[0]
            kind = params.get("kind", ["all"])[0]
            query = normalize_text(params.get("q", [""])[0][:200]).strip()
            try:
                limit = max(1, min(100, int(params.get("limit", ["50"])[0])))
                offset = max(0, min(1000000000, int(params.get("offset", ["0"])[0])))
            except ValueError:
                self.send_json({"error": "Paginação inválida"}, 400)
                return
            outcomes = ("sent", "rejected", "approved_local", "send_failed", "send_unknown", "sending")
            if outcome not in ("all", *outcomes) or kind not in ("all", "comment", "dm"):
                self.send_json({"error": "Filtro inválido"}, 400)
                return
            conditions, values = [], []
            if outcome != "all":
                conditions.append("outcome=?")
                values.append(outcome)
            if kind != "all":
                conditions.append("kind=?")
                values.append(kind)
            if query:
                conditions.append("instr(normalize_history_text(username || ' ' || message_text || ' ' || reply_text), ?) > 0")
                values.append(query)
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            with connect_db() as db:
                db.create_function("normalize_history_text", 1, normalize_text, deterministic=True)
                total = db.execute("SELECT COUNT(*) FROM response_history" + where, values).fetchone()[0]
                rows = db.execute("""SELECT id,kind,username,message_text,reply_text,source,outcome,created_at,imported
                    FROM response_history""" + where + " ORDER BY julianday(created_at) DESC, id DESC LIMIT ? OFFSET ?",
                    (*values, limit, offset)).fetchall()
            self.send_json({"items": [dict(row) for row in rows], "total": total, "limit": limit, "offset": offset})
            return
        if path == "/api/settings":
            with connect_db() as db:
                settings = load_settings(db)
            self.send_json({"settings": settings})
            return
        if path == "/api/items":
            with connect_db() as db:
                settings = load_settings(db)
                rows = db.execute("SELECT * FROM queue ORDER BY updated_at, id").fetchall()
                activity = db.execute("""SELECT source,sender_id,MAX(received_at) AS received_at,time_source
                    FROM direct_activity GROUP BY source,sender_id""").fetchall()
                items = queue_with_priorities(rows, activity, settings["direct"])
                connection = connection_summary(db)
            self.send_json({"items": items, "demo": True, "draft_provider": active_provider_name(),
                            "ai_ready": ai_available(), "connection": connection, "review_settings": settings["review"]})
            return
        if path in ("/", "/index.html"):
            body = (ROOT / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_PATCH(self):
        if not self.require_admin():
            return
        path = urlparse(self.path).path
        if path == "/api/settings":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1000000:
                    raise ValueError("Tamanho de configuração inválido.")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                with connect_db() as db:
                    settings = save_settings(db, data)
                self.send_json({"settings": settings})
            except (ValueError, UnicodeDecodeError) as exc:
                self.send_json({"error": str(exc) if isinstance(exc, ValueError) else "JSON inválido."}, 400)
            return
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[:2] != ["api", "items"]:
            self.send_error(404)
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "JSON inválido"}, 400)
            return
        item_id = parts[2]
        action = data.get("action")
        if action not in ("approve", "reject", "suggest", "suggest_ai"):
            self.send_json({"error": "Ação inválida"}, 400)
            return
        send_item = None
        history_id = None
        with connect_db() as db:
            row = db.execute("SELECT * FROM queue WHERE id=?", (item_id,)).fetchone()
            if row is None:
                self.send_json({"error": "Item não encontrado"}, 404)
                return
            if row["status"] != "pending":
                self.send_json({"error": "Este item já foi revisado"}, 409)
                return
            if action == "suggest":
                suggestion = suggest_local_reply(
                    text=row["text"], kind=row["kind"], event_id=row["id"],
                    previous=str(data.get("draft") or ""),
                    templates=load_settings(db)["templates"],
                )
                if not suggestion:
                    self.send_json({"error": "Esta mensagem precisa de uma resposta escrita pelo administrador."}, 400)
                    return
                self.send_json({"suggestion": suggestion})
                return
            if action == "suggest_ai":
                try:
                    suggestion = generate_ai_reply(text=row["text"], kind=row["kind"], event_id=row["id"],
                                                   personality=load_settings(db)["personality"])
                except DraftGenerationError as exc:
                    self.send_json({"error": str(exc)}, 502)
                    return
                if not suggestion:
                    self.send_json({"error": "Claude pediu revisão manual desta mensagem. Escreva a resposta no cartão."}, 422)
                    return
                self.send_json({"suggestion": suggestion})
                return
            draft = str(data.get("draft", row["draft"])).strip()[:2000]
            if action == "approve" and not draft:
                self.send_json({"error": "Escreva uma sugestão antes de aprovar"}, 400)
                return
            now = datetime.now().astimezone().isoformat()
            if action == "reject":
                changed = db.execute("UPDATE queue SET draft=?, status='rejected', updated_at=? WHERE id=? AND status='pending'", (draft, now, item_id)).rowcount
                if changed != 1:
                    self.send_json({"error": "Este item já foi revisado"}, 409)
                    return
                record_response_history(db, row, "rejected", draft, now)
            elif row["source"] == "instagram":
                # Claim the item before calling Meta so double-clicks cannot send twice.
                db.execute("UPDATE queue SET draft=?, status='sending', updated_at=? WHERE id=? AND status='pending'", (draft, now, item_id))
                if db.execute("SELECT changes()").fetchone()[0] != 1:
                    self.send_json({"error": "Este item já está sendo processado"}, 409)
                    return
                history_id = record_response_history(db, row, "sending", draft, now)
                send_item = dict(db.execute("SELECT * FROM queue WHERE id=?", (item_id,)).fetchone())
            else:
                changed = db.execute("UPDATE queue SET draft=?, status='approved_local', updated_at=? WHERE id=? AND status='pending'", (draft, now, item_id)).rowcount
                if changed != 1:
                    self.send_json({"error": "Este item já foi revisado"}, 409)
                    return
                record_response_history(db, row, "approved_local", draft, now)
            db.commit()

        if action == "approve" and send_item:
            try:
                send_result = send_instagram_reply(send_item, send_item["draft"])
            except urllib.error.HTTPError as exc:
                try:
                    error_payload = json.loads(exc.read().decode("utf-8"))
                    api_error = error_payload.get("error", {})
                    detail = str(api_error.get("message", "A Meta recusou o envio"))[:400]
                except (UnicodeDecodeError, json.JSONDecodeError):
                    detail = "A Meta recusou o envio."
                with connect_db() as db:
                    finish_send(db, item_id, history_id, "pending", "send_failed")
                    db.commit()
                print(f"Falha ao enviar resposta ao Instagram: HTTP {exc.code}; {detail}")
                self.send_json({"error": f"A Meta recusou o envio (HTTP {exc.code}): {detail}"}, 502)
                return
            except ValueError as exc:
                with connect_db() as db:
                    finish_send(db, item_id, history_id, "pending", "send_failed")
                    db.commit()
                self.send_json({"error": str(exc)}, 400)
                return
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                # The request may have reached Meta before the connection failed; prevent an automatic duplicate.
                with connect_db() as db:
                    finish_send(db, item_id, history_id, "send_unknown", "send_unknown")
                    db.commit()
                print(f"Resultado de envio ao Instagram sem confirmação: {type(exc).__name__}")
                self.send_json({"error": "Não consegui confirmar o envio. Confira o Instagram antes de tentar novamente."}, 502)
                return
            if not isinstance(send_result, dict) or not (send_result.get("id") or send_result.get("message_id")):
                with connect_db() as db:
                    finish_send(db, item_id, history_id, "send_unknown", "send_unknown")
                    db.commit()
                self.send_json({"error": "A Meta respondeu sem confirmar o envio. Confira o Instagram antes de tentar novamente."}, 502)
                return
            with connect_db() as db:
                finish_send(db, item_id, history_id, "sent", "sent")
                db.commit()

        with connect_db() as db:
            updated = public_queue_item(db.execute("SELECT * FROM queue WHERE id=?", (item_id,)).fetchone())
        self.send_json({"item": updated, "demo": updated["source"] != "instagram"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/webhooks/instagram", "/api/dev/events"):
            self.send_error(404)
            return
        if path == "/api/dev/events" and os.environ.get("APP_PUBLIC", "0") == "1":
            self.send_json({"error": "Endpoint de demonstração desativado enquanto o servidor é público"}, 404)
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if path == "/webhooks/instagram":
            signature = self.headers.get("X-Hub-Signature-256", "")
            app_secret = os.environ.get("META_APP_SECRET", "")
            expected = "sha256=" + hmac.new(app_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest() if app_secret else ""
            if not app_secret or not hmac.compare_digest(signature, expected):
                self.send_json({"error": "Assinatura do webhook inválida ou META_APP_SECRET não configurado"}, 401)
                return
        elif os.environ.get("APP_ENV", "development") == "production":
            self.send_json({"error": "Endpoint de demonstração desativado"}, 404)
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json({"error": "JSON inválido"}, 400)
            return
        added = ingest_webhook(payload, source="demo" if path == "/api/dev/events" else "instagram")
        self.send_json({"received": True, "new_items": added}, 200)

    def log_message(self, fmt, *args):
        safe_args = list(args)
        if safe_args:
            request_line = str(safe_args[0]).split(" ")
            if len(request_line) >= 3:
                request_line[1] = request_line[1].split("?", 1)[0]
                safe_args[0] = " ".join(request_line)
        print("%s - %s" % (self.log_date_time_string(), fmt % tuple(safe_args)))


if __name__ == "__main__":
    load_local_env()
    API_VERSION = os.environ.get("META_API_VERSION", API_VERSION)
    active_provider_name()
    load_templates()
    connect_db().close()
    print(f"ChatInstagram local em http://{HOST}:{PORT} (provedor de rascunhos: {active_provider_name()}; envio ao Instagram somente após aprovação)")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
