from support_store import init_schema as init_support_schema, incoming as support_incoming, outgoing_command as support_outgoing, assign_topic as support_assign_topic, topics as support_topics
from bot_growth import source_from_args, resolve_uid
import bot_journeys
import vip_store
from vip_flow import affiliation_status, is_progress_action, normalize_email, member_is_present
from vip_handlers import VipOnboarding
import os
import re
import sys
import time
import fcntl
import asyncio
import threading
from datetime import date

import requests
import mysql.connector
from dotenv import load_dotenv
from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError, RetryAfter
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler, CommandHandler, MessageHandler, filters, ContextTypes

load_dotenv()

TOKEN = os.getenv("TOKEN")
CANAL_ID = int(os.getenv("CANAL_ID"))

EXNESS_EMAIL = os.getenv("EXNESS_EMAIL")
EXNESS_PASSWORD = os.getenv("EXNESS_PASSWORD")

BASE_URL = "https://my.exnessaffiliates.com"
EXNESS_SIGNUP_URL = "https://one.exnessonelink.com/a/53a4w57r66"
EXNESS_TUTORIAL_VIDEO_URL = os.getenv("EXNESS_TUTORIAL_VIDEO_URL", "")
REQUEST_TIMEOUT = 15
EXNESS_USER_AGENT = "bot-felipe-exness/1.0"

token_cache = None
token_expiry = 0
token_lock = threading.RLock()
lock_file = None
TOKEN_TTL = 1500  # renova o token a cada 25 minutos (antes de expirar)

EMAIL_REGEX = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
ADMIN_IDS = {
    int(admin_id)
    for admin_id in os.getenv("TELEGRAM_ADMIN_IDS", "").replace(" ", "").split(",")
    if admin_id
}
JOURNEYS_READY = False

BALANCE_RANGES = {
    1: "0-10",
    2: "10-50",
    3: "50-250",
    4: "250-1000",
    5: "1000-5000",
    6: ">5000",
}


# ---------------- BANCO DE DADOS ----------------
def get_db():
    return mysql.connector.connect(
        host=os.getenv("MYSQL_HOST", "localhost"),
        port=int(os.getenv("MYSQL_PORT", 3306)),
        user=os.getenv("MYSQL_USER", "root"),
        password=os.getenv("MYSQL_PASSWORD", ""),
        database=os.getenv("MYSQL_DATABASE", "botexness"),
        connection_timeout=10,
        charset="utf8mb4"
    )


def init_db():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS usuarios_aprovados (
            telegram_id BIGINT PRIMARY KEY,
            email VARCHAR(255) NOT NULL,
            client_uid VARCHAR(255),
            aprovado_em DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS leads_iniciados (
            telegram_id BIGINT PRIMARY KEY,
            username VARCHAR(255),
            first_name VARCHAR(255),
            last_name VARCHAR(255),
            started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_start_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            ja_criei_at DATETIME NULL,
            email_enviado_at DATETIME NULL,
            ultimo_email VARCHAR(255),
            entrou_canal_at DATETIME NULL,
            saiu_canal_at DATETIME NULL,
            ultima_reativacao_at DATETIME NULL,
            ultimo_aviso_atendimento_at DATETIME NULL,
            bot_bloqueado_at DATETIME NULL
        )
    """)
    for coluna, definicao in (
        ("source_first", "VARCHAR(60) NULL"),
        ("source_last", "VARCHAR(60) NULL"),
        ("source_first_at", "DATETIME NULL"),
        ("source_last_at", "DATETIME NULL"),
        ("entrou_canal_at", "DATETIME NULL"),
        ("saiu_canal_at", "DATETIME NULL"),
        ("ultima_reativacao_at", "DATETIME NULL"),
        ("ultimo_aviso_atendimento_at", "DATETIME NULL"),
        ("bot_bloqueado_at", "DATETIME NULL"),
    ):
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'leads_iniciados'
              AND COLUMN_NAME = %s
            """,
            (coluna,)
        )
        if cursor.fetchone()[0] == 0:
            cursor.execute(f"ALTER TABLE leads_iniciados ADD COLUMN {coluna} {definicao}")
    cursor.execute("""
        SELECT COUNT(*)
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'usuarios_aprovados'
          AND COLUMN_NAME = 'client_uid'
    """)
    if cursor.fetchone()[0] == 0:
        cursor.execute("ALTER TABLE usuarios_aprovados ADD COLUMN client_uid VARCHAR(255)")
    conn.commit()
    cursor.close()
    conn.close()
    print("Banco de dados iniciado.")


def registrar_lead_inicio(user, source=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (
            telegram_id, username, first_name, last_name, started_at, last_start_at
        )
        VALUES (%s, %s, %s, %s, NOW(), NOW())
        ON DUPLICATE KEY UPDATE
            username = VALUES(username),
            first_name = VALUES(first_name),
            last_name = VALUES(last_name),
            last_start_at = NOW(),
            bot_bloqueado_at = NULL
        """,
        (user.id, user.username, user.first_name, user.last_name)
    )
    if source:
        cursor.execute("""
            UPDATE leads_iniciados SET
                source_first_at = IF(source_first IS NULL, NOW(), source_first_at),
                source_first = COALESCE(source_first, %s),
                source_last = %s,
                source_last_at = NOW()
            WHERE telegram_id = %s
        """, (source, source, user.id))
    conn.commit()
    cursor.close()
    conn.close()


def registrar_lead_ja_criei(user):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (
            telegram_id, username, first_name, last_name, started_at, last_start_at, ja_criei_at
        )
        VALUES (%s, %s, %s, %s, NOW(), NOW(), NOW())
        ON DUPLICATE KEY UPDATE
            username = VALUES(username),
            first_name = VALUES(first_name),
            last_name = VALUES(last_name),
            ja_criei_at = NOW(),
            bot_bloqueado_at = NULL
        """,
        (user.id, user.username, user.first_name, user.last_name)
    )
    conn.commit()
    cursor.close()
    conn.close()


def registrar_lead_email_enviado(user, email):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (
            telegram_id, username, first_name, last_name, started_at, last_start_at,
            email_enviado_at, ultimo_email
        )
        VALUES (%s, %s, %s, %s, NOW(), NOW(), NOW(), %s)
        ON DUPLICATE KEY UPDATE
            username = VALUES(username),
            first_name = VALUES(first_name),
            last_name = VALUES(last_name),
            email_enviado_at = NOW(),
            ultimo_email = VALUES(ultimo_email),
            bot_bloqueado_at = NULL
        """,
        (user.id, user.username, user.first_name, user.last_name, email)
    )
    conn.commit()
    cursor.close()
    conn.close()


def registrar_lead_entrou_canal(user):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (
            telegram_id, username, first_name, last_name, started_at, last_start_at,
            entrou_canal_at, saiu_canal_at
        )
        VALUES (%s, %s, %s, %s, NOW(), NOW(), NOW(), NULL)
        ON DUPLICATE KEY UPDATE
            username = VALUES(username),
            first_name = VALUES(first_name),
            last_name = VALUES(last_name),
            entrou_canal_at = NOW(),
            saiu_canal_at = NULL,
            bot_bloqueado_at = NULL
        """,
        (user.id, user.username, user.first_name, user.last_name)
    )
    conn.commit()
    cursor.close()
    conn.close()


def registrar_lead_saiu_canal(user):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (
            telegram_id, username, first_name, last_name, started_at, last_start_at,
            saiu_canal_at
        )
        VALUES (%s, %s, %s, %s, NOW(), NOW(), NOW())
        ON DUPLICATE KEY UPDATE
            username = VALUES(username),
            first_name = VALUES(first_name),
            last_name = VALUES(last_name),
            saiu_canal_at = NOW()
        """,
        (user.id, user.username, user.first_name, user.last_name)
    )
    conn.commit()
    cursor.close()
    conn.close()


def listar_leads_pendentes():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT
            l.telegram_id,
            l.username,
            l.first_name,
            l.last_name,
            l.started_at,
            l.last_start_at,
            l.ja_criei_at,
            l.email_enviado_at,
            l.ultimo_email,
            l.entrou_canal_at,
            l.saiu_canal_at,
            l.bot_bloqueado_at,
            u.telegram_id IS NOT NULL AS aprovado
        FROM leads_iniciados l
        LEFT JOIN usuarios_aprovados u ON u.telegram_id = l.telegram_id
        WHERE l.bot_bloqueado_at IS NULL
          AND (
              u.telegram_id IS NULL
              OR l.entrou_canal_at IS NULL
              OR l.saiu_canal_at IS NOT NULL
          )
        ORDER BY l.last_start_at DESC
    """)
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result


def listar_todos_leads():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT
            l.telegram_id,
            l.username,
            l.first_name,
            l.last_name,
            l.started_at,
            l.last_start_at,
            l.ultimo_email,
            l.entrou_canal_at,
            l.saiu_canal_at,
            l.bot_bloqueado_at,
            u.telegram_id IS NOT NULL AS aprovado
        FROM leads_iniciados l
        LEFT JOIN usuarios_aprovados u ON u.telegram_id = l.telegram_id
        WHERE l.bot_bloqueado_at IS NULL
        ORDER BY l.last_start_at DESC
    """)
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result


def contar_leads_bloqueados():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT COUNT(*)
        FROM leads_iniciados
        WHERE bot_bloqueado_at IS NOT NULL
    """)
    total = cursor.fetchone()[0]
    cursor.close()
    conn.close()
    return total


def registrar_lead_reativado(telegram_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE leads_iniciados
        SET ultima_reativacao_at = NOW()
        WHERE telegram_id = %s
        """,
        (telegram_id,)
    )
    conn.commit()
    cursor.close()
    conn.close()


def registrar_bot_bloqueado(telegram_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (telegram_id, started_at, last_start_at, bot_bloqueado_at)
        VALUES (%s, NOW(), NOW(), NOW())
        ON DUPLICATE KEY UPDATE bot_bloqueado_at = NOW()
        """,
        (telegram_id,)
    )
    conn.commit()
    cursor.close()
    conn.close()


def deve_enviar_aviso_atendimento(telegram_id, intervalo_horas=12):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT 1
        FROM leads_iniciados
        WHERE telegram_id = %s
          AND ultimo_aviso_atendimento_at IS NOT NULL
          AND ultimo_aviso_atendimento_at >= DATE_SUB(NOW(), INTERVAL %s HOUR)
        """,
        (telegram_id, intervalo_horas)
    )
    aviso_recente = cursor.fetchone() is not None
    cursor.close()
    conn.close()
    return not aviso_recente


def registrar_aviso_atendimento(telegram_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO leads_iniciados (telegram_id, started_at, last_start_at, ultimo_aviso_atendimento_at)
        VALUES (%s, NOW(), NOW(), NOW())
        ON DUPLICATE KEY UPDATE ultimo_aviso_atendimento_at = NOW()
        """,
        (telegram_id,)
    )
    conn.commit()
    cursor.close()
    conn.close()


def erro_bot_bloqueado(erro: Exception) -> bool:
    texto = str(erro).lower()
    return "bot was blocked by the user" in texto or "forbidden" in texto and "blocked" in texto


def usuario_aprovado(telegram_id: int) -> bool:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM usuarios_aprovados WHERE telegram_id = %s", (telegram_id,))
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result is not None


def resolver_uid_novo_cliente(client_uid, telegram_id):
    token = login_exness()
    if not token or not client_uid:
        return client_uid
    rows = []
    offset = 0
    deadline = time.monotonic() + 20
    try:
        for _ in range(50):
            if time.monotonic() > deadline:
                return client_uid
            response = _chamar_api_relatorio_clientes(token, limit=100, offset=offset)
            if response.status_code != 200:
                return client_uid
            payload = response.json()
            page = payload.get("data")
            if not isinstance(page, list):
                return client_uid
            rows.extend(page)
            total = payload.get("totals", {}).get("count")
            offset += len(page)
            if not page or (total is not None and offset >= int(total)) or (total is None and len(page) < 100):
                if total is not None and offset < int(total):
                    return client_uid
                occupied = [u.get("client_uid") for u in listar_client_uids() if u.get("telegram_id") != telegram_id]
                return resolve_uid(client_uid, rows, occupied) or client_uid
        return client_uid
    except Exception:
        print("UID completo não resolvido; identificador original preservado.")
        return client_uid


def aprovar_usuario(telegram_id: int, email: str, client_uid=None):
    # O UID verificado pode ser abreviado. A guarda reconhece prefixos sem
    # paginar o relatorio completo antes de liberar o cadastro.
    vip_store.approve(telegram_id, email, client_uid)


def estatisticas_usuarios():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT
            COUNT(*) AS total,
            SUM(client_uid IS NOT NULL AND client_uid <> '') AS com_client_uid
        FROM usuarios_aprovados
    """)
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result


def listar_client_uids():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT telegram_id, email, client_uid
        FROM usuarios_aprovados
        WHERE client_uid IS NOT NULL AND client_uid <> ''
        ORDER BY aprovado_em DESC
    """)
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result


def listar_client_uids_para_disparo():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT u.telegram_id, u.email, u.client_uid
        FROM usuarios_aprovados u
        LEFT JOIN leads_iniciados l ON l.telegram_id = u.telegram_id
        WHERE u.client_uid IS NOT NULL
          AND u.client_uid <> ''
          AND (l.bot_bloqueado_at IS NULL OR l.telegram_id IS NULL)
        ORDER BY u.aprovado_em DESC
    """)
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result


def listar_usuarios_aprovados():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT telegram_id, email, client_uid
        FROM usuarios_aprovados
        ORDER BY aprovado_em DESC
    """)
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result


def mapear_usuarios_por_client_uid(client_uids):
    client_uids = [uid for uid in client_uids if uid and uid != "indisponível"]
    if not client_uids:
        return {}

    usuarios = listar_client_uids()
    mapa = {}

    for client_uid in client_uids:
        client_uid_normalizado = client_uid.lower()
        for usuario in usuarios:
            uid_salvo = (usuario.get("client_uid") or "").lower()
            if (
                uid_salvo == client_uid_normalizado
                or client_uid_normalizado.startswith(f"{uid_salvo}-")
                or client_uid_normalizado.startswith(uid_salvo)
            ):
                mapa[client_uid] = usuario
                break

    return mapa


def buscar_usuario_aprovado(valor: str):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    valor = valor.strip().lower()

    if valor.isdigit():
        cursor.execute(
            """
            SELECT telegram_id, email, client_uid, aprovado_em
            FROM usuarios_aprovados
            WHERE telegram_id = %s
               OR LOWER(client_uid) = %s
               OR LOWER(client_uid) LIKE %s
            ORDER BY
                CASE
                    WHEN telegram_id = %s THEN 0
                    WHEN LOWER(client_uid) = %s THEN 1
                    ELSE 2
                END,
                aprovado_em DESC
            LIMIT 1
            """,
            (int(valor), valor, f"{valor}%", int(valor), valor)
        )
    else:
        cursor.execute(
            """
            SELECT telegram_id, email, client_uid, aprovado_em
            FROM usuarios_aprovados
            WHERE LOWER(email) = %s
               OR LOWER(client_uid) = %s
               OR LOWER(client_uid) LIKE %s
            ORDER BY
                CASE
                    WHEN LOWER(email) = %s THEN 0
                    WHEN LOWER(client_uid) = %s THEN 1
                    ELSE 2
                END,
                aprovado_em DESC
            LIMIT 1
            """,
            (valor, valor, f"{valor}%", valor, valor)
        )
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result


# ---------------- API EXNESS ----------------
def headers_exness(token=None):
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": EXNESS_USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"JWT {token}"
    return headers


def resumo_erro_response(response):
    content_type = response.headers.get("content-type", "")
    if "text/html" in content_type:
        return f"HTTP {response.status_code}: resposta HTML/Cloudflare em vez de JSON"
    return f"HTTP {response.status_code} ({content_type or 'formato não informado'})"


def valor_verdadeiro(valor):
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, (int, float)):
        return valor != 0
    if isinstance(valor, str):
        return valor.strip().lower() in {"true", "1", "yes", "sim", "active", "approved", "vinculado"}
    if isinstance(valor, dict):
        for chave in ("affiliation", "is_affiliated", "affiliated", "status", "approved", "active"):
            if chave in valor and valor_verdadeiro(valor[chave]):
                return True
        return bool(valor.get("client_uid") or valor.get("uid"))
    return False


def afiliacao_confirmada(data):
    return affiliation_status(data) == "vinculado"


def resumo_dados_afiliacao(data):
    if not isinstance(data, dict):
        return str(type(data).__name__)

    campos = []
    for chave in ("affiliation", "is_affiliated", "affiliated", "partner_affiliation", "client_uid"):
        if chave in data:
            campos.append(f"{chave}={data.get(chave)!r}")

    if campos:
        return ", ".join(campos)

    return f"campos retornados: {', '.join(sorted(data.keys())[:10])}"


def login_exness(force=False, invalid_token=None):
    with token_lock:
        if force and invalid_token and token_cache and token_cache != invalid_token and time.time() < token_expiry:
            return token_cache
        return _login_exness(force=force)


def _login_exness(force=False):
    global token_cache, token_expiry

    if token_cache and not force and time.time() < token_expiry:
        return token_cache

    url = f"{BASE_URL}/api/v2/auth/"

    payload = {
        "login": EXNESS_EMAIL,
        "password": EXNESS_PASSWORD
    }

    try:
        response = requests.post(url, json=payload, headers=headers_exness(), timeout=REQUEST_TIMEOUT)

        if response.status_code == 200:
            data = response.json()
            token_cache = data.get("token")
            token_expiry = time.time() + TOKEN_TTL
            print("Token renovado com sucesso.")
            return token_cache
        else:
            print("Erro login:", resumo_erro_response(response))
            token_cache = None
            token_expiry = 0
            return None
    except Exception as e:
        print("Erro conexão:", type(e).__name__)
        token_cache = None
        token_expiry = 0
        return None


def _chamar_api_afiliado(email, token):
    url = f"{BASE_URL}/api/partner/affiliation/"
    return requests.post(url, json={"email": email}, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def _chamar_api_relatorio_cliente(client_uid, token):
    url = f"{BASE_URL}/api/v2/reports/clients/"
    params = {
        "limit": 100,
        "offset": 0,
    }
    return requests.get(url, params=params, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def _chamar_api_relatorio_clientes(token, limit=100, offset=0):
    url = f"{BASE_URL}/api/v2/reports/clients/"
    params = {
        "limit": limit,
        "offset": offset,
    }
    return requests.get(url, params=params, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def _chamar_api_wallet_total(token):
    url = f"{BASE_URL}/api/wallet/total/"
    return requests.get(url, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def _chamar_api_wallet_accounts(token):
    url = f"{BASE_URL}/api/wallet/accounts/"
    return requests.get(url, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def _chamar_api_rewards(token, limit=5, offset=0, extra_params=None):
    url = f"{BASE_URL}/api/reports/rewards/"
    params = {
        "limit": limit,
        "offset": offset,
        "ordering": "-reward_date",
    }
    if extra_params:
        params.update(extra_params)
    return requests.get(url, params=params, headers=headers_exness(token), timeout=REQUEST_TIMEOUT)


def verificar_afiliado(email):
    status, data = verificar_status_afiliacao(email)
    return data if status == "vinculado" else None


def verificar_status_afiliacao(email):
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return "erro", None

    try:
        response = _chamar_api_afiliado(email, token)

        if response.status_code == 401:
            print("Token expirado na verificação de status, renovando...")
            token = login_exness(force=True, invalid_token=token)
            if not token:
                return "erro", None
            response = _chamar_api_afiliado(email, token)

        if response.status_code != 200:
            print("Erro status afiliação:", resumo_erro_response(response))
            return "erro", None

        data = response.json()
        status = affiliation_status(data)
        print("Consulta de vínculo concluída:", status)
        return status, data if isinstance(data, dict) else None

    except Exception as e:
        print("Erro ao verificar status de afiliado:", type(e).__name__)
        return "erro", None


def buscar_relatorio_cliente(client_uid):
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return None

    try:
        limit = 100
        offset = 0

        while True:
            response = _chamar_api_relatorio_clientes(token, limit=limit, offset=offset)

            if response.status_code == 401:
                print("Token expirado no relatório, renovando...")
                token = login_exness(force=True, invalid_token=token)
                if not token:
                    return None
                response = _chamar_api_relatorio_clientes(token, limit=limit, offset=offset)

            if response.status_code != 200:
                print("Erro relatório cliente:", resumo_erro_response(response))
                return None

            data = response.json()
            clientes = data.get("data", [])
            if not clientes:
                return None

            for cliente in clientes:
                relatorio_uid = cliente.get("client_uid") or ""
                if relatorio_uid == client_uid or relatorio_uid.startswith(f"{client_uid}-"):
                    return cliente

            if len(clientes) < limit:
                return None

            total = data.get("totals", {}).get("count")
            offset += limit
            if total is not None and offset >= total:
                return None

    except Exception as e:
        print("Erro ao buscar relatório cliente:", e)
        return None


def buscar_relatorios_clientes_por_uid(client_uids):
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return {}, "erro_login"

    uids_pendentes = {uid for uid in client_uids if uid}
    relatorios = {}
    limit = 100
    offset = 0

    try:
        while True:
            response = _chamar_api_relatorio_clientes(token, limit=limit, offset=offset)

            if response.status_code == 401:
                print("Token expirado no relatório geral, renovando...")
                token = login_exness(force=True, invalid_token=token)
                if not token:
                    return relatorios, "erro_login"
                response = _chamar_api_relatorio_clientes(token, limit=limit, offset=offset)

            if response.status_code != 200:
                erro = resumo_erro_response(response)
                print("Erro relatório clientes:", erro)
                return relatorios, erro

            data = response.json()
            clientes = data.get("data", [])
            if not clientes:
                return relatorios, None

            for cliente in clientes:
                relatorio_uid = cliente.get("client_uid") or ""
                uid_encontrado = next(
                    (
                        uid
                        for uid in uids_pendentes
                        if relatorio_uid == uid or relatorio_uid.startswith(f"{uid}-")
                    ),
                    None
                )
                if uid_encontrado:
                    relatorios[uid_encontrado] = cliente
                    uids_pendentes.remove(uid_encontrado)

            if not uids_pendentes or len(clientes) < limit:
                return relatorios, None

            total = data.get("totals", {}).get("count")
            offset += limit
            if total is not None and offset >= total:
                return relatorios, None

    except Exception as e:
        print("Erro ao buscar relatórios de clientes:", e)
        return relatorios, str(e)


def buscar_financeiro_parceiro():
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return None, "erro_login"

    try:
        wallet_total = _chamar_api_wallet_total(token)
        wallet_accounts = _chamar_api_wallet_accounts(token)
        rewards = _chamar_api_rewards(token)

        if 401 in (wallet_total.status_code, wallet_accounts.status_code, rewards.status_code):
            print("Token expirado no financeiro do parceiro, renovando...")
            token = login_exness(force=True, invalid_token=token)
            if not token:
                return None, "erro_login"
            wallet_total = _chamar_api_wallet_total(token)
            wallet_accounts = _chamar_api_wallet_accounts(token)
            rewards = _chamar_api_rewards(token)

        if rewards.status_code == 400:
            rewards = requests.get(
                f"{BASE_URL}/api/reports/rewards/",
                params={"limit": 5, "offset": 0},
                headers=headers_exness(token),
                timeout=REQUEST_TIMEOUT
            )

        for nome, response in (
            ("wallet_total", wallet_total),
            ("wallet_accounts", wallet_accounts),
            ("rewards", rewards),
        ):
            if response.status_code != 200:
                erro = f"{nome}: {resumo_erro_response(response)}"
                print("Erro financeiro parceiro:", erro)
                return None, erro

        return {
            "wallet_total": wallet_total.json(),
            "wallet_accounts": wallet_accounts.json().get("accounts", []),
            "rewards": rewards.json(),
        }, None

    except Exception as e:
        print("Erro ao buscar financeiro do parceiro:", e)
        return None, str(e)


def buscar_rewards(extra_params=None, limit=100, max_pages=10):
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return [], {}, "erro_login"

    dados = []
    totals = {}
    offset = 0

    try:
        for _ in range(max_pages):
            response = _chamar_api_rewards(token, limit=limit, offset=offset, extra_params=extra_params)

            if response.status_code == 401:
                print("Token expirado no relatório de recompensas, renovando...")
                token = login_exness(force=True, invalid_token=token)
                if not token:
                    return dados, totals, "erro_login"
                response = _chamar_api_rewards(token, limit=limit, offset=offset, extra_params=extra_params)

            if response.status_code == 400 and extra_params and "ordering" in extra_params:
                extra_params = {key: value for key, value in extra_params.items() if key != "ordering"}
                response = _chamar_api_rewards(token, limit=limit, offset=offset, extra_params=extra_params)

            if response.status_code != 200:
                erro = resumo_erro_response(response)
                print("Erro relatório de recompensas:", erro)
                return dados, totals, erro

            payload = response.json()
            pagina = payload.get("data", [])
            totals = payload.get("totals", totals)

            if not pagina:
                return dados, totals, None

            dados.extend(pagina)

            total = totals.get("count")
            offset += limit
            if len(pagina) < limit or (total is not None and offset >= total):
                return dados, totals, None

        return dados, totals, None

    except Exception as e:
        print("Erro ao buscar recompensas:", e)
        return dados, totals, str(e)


def buscar_top_clientes(limit=10):
    rewards, totals, erro = buscar_rewards(limit=100, max_pages=50)
    if erro:
        return [], totals, erro

    clientes = {}
    for item in rewards:
        client_uid = item.get("client_uid") or "indisponível"
        resumo = clientes.setdefault(
            client_uid,
            {
                "client_uid": client_uid,
                "reward_usd": 0.0,
                "volume_mln_usd": 0.0,
                "orders_count": 0,
                "registros": 0,
            }
        )
        resumo["reward_usd"] += float(item.get("reward_usd") or 0)
        resumo["volume_mln_usd"] += float(item.get("volume_mln_usd") or 0)
        resumo["orders_count"] += int(item.get("orders_count") or 0)
        resumo["registros"] += 1

    top = sorted(clientes.values(), key=lambda item: item["reward_usd"], reverse=True)
    return top[:limit], totals, None


def buscar_recompensas_hoje():
    hoje = date.today().isoformat()
    return buscar_rewards(
        extra_params={
            "reward_date_from": hoje,
            "reward_date_to": hoje,
        },
        limit=100,
        max_pages=20
    )


def formatar_usd(valor):
    try:
        return f"${float(valor):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def formatar_numero(valor):
    try:
        return f"{float(valor):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def contar_faixas(relatorios, campo):
    contagem = {codigo: 0 for codigo in BALANCE_RANGES}
    sem_info = 0

    for relatorio in relatorios:
        valor = relatorio.get(campo)
        if valor in contagem:
            contagem[valor] += 1
        else:
            sem_info += 1

    return contagem, sem_info


def formatar_contagem_faixas(titulo, contagem, sem_info):
    linhas = [f"\n{titulo}:"]
    for codigo, faixa in BALANCE_RANGES.items():
        linhas.append(f"{faixa}: {contagem.get(codigo, 0)}")
    if sem_info:
        linhas.append(f"Sem informação: {sem_info}")
    return linhas


def buscar_usuarios_sem_primeiro_deposito():
    usuarios = listar_client_uids_para_disparo()
    if not usuarios:
        return [], 0, 0, None

    relatorios, erro = buscar_relatorios_clientes_por_uid([user["client_uid"] for user in usuarios])
    usuarios_sem_deposito = []

    for usuario in usuarios:
        relatorio = relatorios.get(usuario["client_uid"])
        if relatorio and not relatorio.get("ftd_received"):
            usuario = dict(usuario)
            usuario["relatorio"] = relatorio
            usuarios_sem_deposito.append(usuario)

    return usuarios_sem_deposito, len(usuarios), len(relatorios), erro


# ---------------- BOT ----------------
def teclado_menu_usuario():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Criar conta Exness", url=EXNESS_SIGNUP_URL)],
        [InlineKeyboardButton("✅ Já criei minha conta", callback_data="ja_criei_conta")],
        [InlineKeyboardButton("🔁 Já tenho conta Exness", callback_data="ja_tenho_conta")],
        [InlineKeyboardButton("🔗 Receber convite do canal", callback_data="receber_convite_canal")],
        [InlineKeyboardButton("💬 Falar com suporte", callback_data="falar_suporte")],
        [InlineKeyboardButton("📘 Receber orientações opcionais", callback_data="journey_optin")],
    ])


def teclado_cta_exness():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Retomar meu cadastro", callback_data="menu_vip")],
        [InlineKeyboardButton("💬 Preciso de ajuda", callback_data="falar_suporte")],
    ])


def teclado_mudar_parceiro():
    botoes = []
    if EXNESS_TUTORIAL_VIDEO_URL:
        botoes.append([InlineKeyboardButton("▶️ Ver tutorial em vídeo", url=EXNESS_TUTORIAL_VIDEO_URL)])
    botoes.append([InlineKeyboardButton("🚀 Criar nova conta pelo link oficial", url=EXNESS_SIGNUP_URL)])
    botoes.append([InlineKeyboardButton("✅ Já alterei, quero liberar acesso", callback_data="ja_criei_conta")])
    return InlineKeyboardMarkup(botoes)


def teclado_criar_conta():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Criar nova conta pelo link correto", url=EXNESS_SIGNUP_URL)],
    ])


def teclado_entrar_canal(invite_link):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Entrar no canal agora", url=invite_link)],
    ])


def texto_depois_do_comando(update: Update) -> str:
    texto = update.message.text or ""
    partes = texto.split(maxsplit=1)
    if len(partes) < 2:
        return ""
    return partes[1].strip()


def conteudo_texto(texto: str):
    return {
        "tipo": "texto",
        "texto": texto.strip(),
    }


def conteudo_foto(update: Update):
    foto = update.message.photo[-1]
    return {
        "tipo": "foto",
        "file_id": foto.file_id,
        "caption": (update.message.caption or "").strip(),
    }


def conteudo_da_mensagem(update: Update):
    if update.message.photo:
        return conteudo_foto(update)
    return conteudo_texto(update.message.text or "")


def conteudo_vazio(conteudo) -> bool:
    if not conteudo:
        return True
    if conteudo["tipo"] == "foto":
        return not conteudo.get("file_id")
    return not conteudo.get("texto")


def nome_usuario_telegram(user):
    partes = []
    if user.first_name:
        partes.append(user.first_name)
    if user.last_name:
        partes.append(user.last_name)
    nome = " ".join(partes).strip() or "Sem nome"
    if user.username:
        nome += f" (@{user.username})"
    return nome


async def enviar_telegram(call, **kwargs):
    # Somente uma recusa explicita por limite permite repetir com seguranca.
    # Timeouts ficam para revisao, pois o Telegram pode ter aceitado o envio.
    for attempt in range(3):
        try:
            return await call(**kwargs)
        except RetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(float(exc.retry_after) + 0.1)


async def enviar_conteudo(bot, chat_id, conteudo, reply_markup=None):
    if conteudo["tipo"] == "foto":
        caption = conteudo.get("caption") or None
        if caption and len(caption) > 1024:
            await enviar_telegram(bot.send_photo, chat_id=chat_id, photo=conteudo["file_id"], reply_markup=reply_markup)
            await enviar_telegram(bot.send_message, chat_id=chat_id, text=caption)
        else:
            await enviar_telegram(bot.send_photo,
                chat_id=chat_id,
                photo=conteudo["file_id"],
                caption=caption,
                reply_markup=reply_markup
            )
        return

    await enviar_telegram(bot.send_message,
        chat_id=chat_id,
        text=conteudo["texto"],
        reply_markup=reply_markup
    )


def support_user(user):
    return {"id": user.id, "username": user.username, "first_name": user.first_name, "last_name": user.last_name}


def safe_support_incoming(user, message_id, kind, text="", file_id=None):
    try:
        support_incoming(support_user(user), message_id, kind, text, file_id)
    except Exception:
        print("[suporte] Não foi possível registrar a mensagem recebida.")


def safe_support_outgoing(telegram_id, content):
    try:
        support_outgoing(telegram_id, content)
    except Exception:
        print("[suporte] A resposta foi enviada, mas o registro de histórico falhou.")


async def support_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id in ADMIN_IDS or not update.message:
        return
    kind = "voice" if update.message.voice else "document" if update.message.document else "video" if update.message.video else "other"
    await asyncio.to_thread(safe_support_incoming, update.effective_user, update.message.message_id, kind, update.message.caption or "[Formato recebido: " + kind + ". Consulte no Telegram.]")


async def avisar_admins_mensagem_usuario(context: ContextTypes.DEFAULT_TYPE, user, conteudo, message_id=None, private_chat=False):
    if conteudo_vazio(conteudo):
        return

    if private_chat:
        await asyncio.to_thread(safe_support_incoming, user, message_id, "photo" if conteudo.get("tipo") == "foto" else "text", conteudo.get("caption", "") if conteudo.get("tipo") == "foto" else conteudo.get("texto", ""), conteudo.get("file_id"))

    cabecalho = (
        "Nova mensagem recebida no bot:\n\n"
        f"Nome: {nome_usuario_telegram(user)}\n"
        f"Telegram ID: {user.id}\n\n"
        "Para responder:\n"
        f"/responder {user.id} sua mensagem aqui"
    )

    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=cabecalho)
            await enviar_conteudo(context.bot, admin_id, conteudo)
        except TelegramError as e:
            print(f"Erro ao avisar admin {admin_id} sobre mensagem de {user.id}: {e}")


async def responder_aviso_atendimento(update: Update, incluir_orientacao_email=False):
    user_id = update.effective_user.id
    if not await asyncio.to_thread(deve_enviar_aviso_atendimento, user_id):
        return

    texto = "Recebi sua mensagem. Vou te responder por aqui."
    if incluir_orientacao_email:
        texto += (
            "\n\nSe você quer liberar o acesso automaticamente, envie apenas o e-mail cadastrado na Exness.\n\n"
            "Exemplo: seuemail@gmail.com"
        )

    await update.message.reply_text(texto)
    await asyncio.to_thread(registrar_aviso_atendimento, user_id)


async def enviar_convite_canal(message, bot, texto_inicial="✅ Acesso aprovado!", telegram_id=None):
    if telegram_id is None:
        raise ValueError("Informe o Telegram aprovado para gerar o convite.")
    await vip.send_invite(message, bot, telegram_id, texto_inicial)


def admin_autorizado(update: Update) -> bool:
    return update.effective_user and update.effective_user.id in ADMIN_IDS


async def exigir_admin(update: Update) -> bool:
    if admin_autorizado(update):
        return True

    await update.message.reply_text(
        "Este comando é exclusivo da administração. Use /start para acessar o VIP ou /suporte para pedir ajuda."
    )
    return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.menu(update, context)


async def journey_pause_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Group -2 executes before every existing private message/callback handler."""
    if not update.effective_user or not update.effective_chat or update.effective_chat.type != 'private':
        return
    if update.effective_user.id in ADMIN_IDS:
        return
    # Consentimento explicito e progresso no cadastro preservam a inscricao.
    # Atendimento, duvidas e comandos de pausa/saida interrompem as orientacoes.
    text = update.message.text if update.message else ''
    if text and text.split() and text.split()[0].split('@')[0].lower() == '/orientacoes':
        return
    if update.callback_query and update.callback_query.data == 'journey_optin':
        return
    progress = is_progress_action(text, update.callback_query.data if update.callback_query else None)
    if progress and not normalize_email(text):
        return
    if normalize_email(text, allow_sentence=True):
        try:
            current = await asyncio.to_thread(vip_store.state, update.effective_user.id)
            if current['mode'] == 'email' or (progress and current['mode'] != 'support'):
                return
        except Exception:
            pass  # Em caso de duvida, preservar a regra conservadora de pausa.
    try:
        await asyncio.to_thread(bot_journeys.pause_on_reply, update.effective_user.id)
    except Exception:
        # The store retains a pending pause in memory. Worker preflight refuses
        # this recipient and drains the backlog before any future tick.
        print('[orientações] Pausa pendente; envios automáticos aguardam o registro.')


async def orientacoes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.type != 'private':
        return
    if update.callback_query:
        await update.callback_query.answer()
    message = update.effective_message
    try:
        await asyncio.to_thread(bot_journeys.subscribe, update.effective_user.id)
    except Exception:
        await message.reply_text('Não consegui registrar seu pedido agora. Tente /orientacoes mais tarde.')
        return
    await message.reply_text(
        'Você pediu para receber orientações opcionais por aqui, no máximo uma por dia.\n\n'
        'Elas pausam quando você pede atendimento ou envia uma dúvida. Para pausar, use /pausar_orientacoes. '
        'Para retomar, use /orientacoes. '
        'Para sair a qualquer momento, use /parar_orientacoes.\n\n'
        'Use /suporte se precisar conversar com o atendimento.'
    )


async def pausar_orientacoes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(bot_journeys.pause_on_reply, update.effective_user.id)
    await update.effective_message.reply_text('Orientações pausadas. Para retomar, use /orientacoes; para cancelar, use /parar_orientacoes.')


async def parar_orientacoes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.type != 'private':
        return
    try:
        await asyncio.to_thread(bot_journeys.unsubscribe, update.effective_user.id)
    except Exception:
        await update.effective_message.reply_text('Não consegui registrar a saída agora. As orientações ficam pausadas com sua resposta; tente /parar_orientacoes novamente mais tarde.')
        return
    await update.effective_message.reply_text('Você saiu das orientações opcionais. Seu acesso ao bot e ao suporte continua disponível.')


async def journey_worker(app):
    # Startup does not generate announcements or automatically enroll anyone.
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(bot_journeys.run_tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            print('[orientações] Verificação indisponível; nenhuma repetição automática de envio.')


async def iniciar_integracoes(app):
    await configurar_menu(app)
    if JOURNEYS_READY:
        app.bot_data['journey_worker'] = asyncio.create_task(journey_worker(app))


async def parar_integracoes(app):
    task = app.bot_data.pop('journey_worker', None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def ja_criei_conta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.ask_email(update, context)


async def ja_tenho_conta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.ask_email(update, context)


async def receber_convite_canal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.invite_callback(update, context)


async def convite_canal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.invite_callback(update, context)


def support_topic_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data="support_topic:" + key)]
        for key, label in support_topics().items() if key != "unclassified"
    ])


async def support_topic_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.message or query.message.chat.type != "private":
        await query.answer("Use o suporte na conversa privada com o bot.")
        return
    topic = query.data.removeprefix("support_topic:")
    if topic not in support_topics() or topic == "unclassified":
        await query.answer("Assunto inválido.")
        return
    await query.answer()
    try:
        result = await asyncio.to_thread(support_assign_topic, {
            "telegram_id": str(query.from_user.id), "topic": topic,
            "event_key": "topic:" + str(query.id)
        })
    except Exception:
        await query.message.reply_text("Não consegui registrar o assunto agora. Pode escrever sua dúvida por aqui; o atendimento continua disponível.")
        return
    if result.get("duplicate"):
        return
    await asyncio.to_thread(vip_store.set_mode, query.from_user.id, 'support')
    await query.message.reply_text(
        "Assunto registrado: " + support_topics()[result["topic"]] + ".\n\n"
        "Pode mandar sua dúvida nesta conversa. A equipe responderá por aqui."
    )


async def falar_suporte_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not query.message or query.message.chat.type != "private":
        return
    await asyncio.to_thread(registrar_lead_inicio, query.from_user)
    await asyncio.to_thread(vip_store.set_mode, query.from_user.id, 'support')
    current = await asyncio.to_thread(vip_store.state, query.from_user.id)
    description = "Solicitou atendimento pelo bot. Última consulta: " + str(current.get('validation_status') or 'não realizada')
    if current.get('ultimo_email'):
        description += ". E-mail informado: " + current['ultimo_email']
    await asyncio.to_thread(safe_support_incoming, query.from_user, None, "event", description)
    await vip.record(query.from_user.id, 'suporte_aberto', str(update.update_id))
    await query.message.reply_text(
        "Qual é o assunto do atendimento? Escolha abaixo ou escreva sua dúvida diretamente nesta conversa.",
        reply_markup=support_topic_keyboard()
    )


async def suporte(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or update.effective_chat.type != "private":
        return
    await asyncio.to_thread(registrar_lead_inicio, update.effective_user)
    await asyncio.to_thread(vip_store.set_mode, update.effective_user.id, 'support')
    current = await asyncio.to_thread(vip_store.state, update.effective_user.id)
    description = "Solicitou atendimento pelo bot. Última consulta: " + str(current.get('validation_status') or 'não realizada')
    if current.get('ultimo_email'):
        description += ". E-mail informado: " + current['ultimo_email']
    await asyncio.to_thread(safe_support_incoming, update.effective_user, update.message.message_id, "event", description)
    await vip.record(update.effective_user.id, 'suporte_aberto', str(update.update_id))
    await update.message.reply_text(
        "Qual é o assunto do atendimento? Escolha abaixo ou escreva sua dúvida diretamente nesta conversa.",
        reply_markup=support_topic_keyboard()
    )


async def meu_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Seu Telegram ID é: {update.effective_user.id}")


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    await update.message.reply_text(
        "Painel admin\n\n"
        "/funil [dias] - etapas e resultados por origem\n"
        "/origens [campanha] - links para identificar novos leads\n\n"
        "Leads e mensagens:\n"
        "/leads_pendentes - conta quem começou e ainda não finalizou\n"
        "/reativar_pendentes mensagem - chama leads pendentes com botão de cadastro/convite\n"
        "/mensagem_leads - pede texto ou imagem com legenda e mostra prévia\n"
        "/confirmar_mensagem_leads - confirma o envio da última prévia\n"
        "/cancelar_mensagem_leads - cancela a última prévia\n"
        "/mensagem_sem_deposito - mensagem para usuários sem primeiro depósito\n"
        "/confirmar_mensagem_sem_deposito - confirma envio para sem depósito\n"
        "/cancelar_mensagem_sem_deposito - cancela envio para sem depósito\n"
        "/mensagem_lead ID - pede texto ou imagem com legenda para uma pessoa\n\n"
        "Atendimento:\n"
        "/responder ID mensagem - responde uma pessoa pelo bot\n\n"
        "Usuários e liberação:\n"
        "/resumo - total de usuários aprovados\n"
        "/usuario email_ou_id - consulta um usuário aprovado\n"
        "/liberar ID email - libera acesso manualmente\n\n"
        "Exness e financeiro:\n"
        "/depositos - conta usuários com primeiro depósito\n"
        "/saldos - mostra faixas de saldo dos clientes\n"
        "/verificar_parceiros - confere se aprovados ainda estão vinculados\n"
        "/financeiro - resumo da conta parceira\n"
        "/top_clientes - ranking por recompensa\n"
        "/recompensas_hoje - recompensas do dia\n\n"
        "Exemplos:\n"
        "/mensagem_lead 123456789\n"
        "/responder 123456789 Oi, consigo te ajudar sim.\n"
        "/mensagem_leads\n"
        "/mensagem_sem_deposito\n"
        "/reativar_pendentes Ainda dá tempo de liberar seu acesso gratuito."
    )


async def resumo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    stats = await asyncio.to_thread(estatisticas_usuarios)
    total = stats["total"] or 0
    com_client_uid = stats["com_client_uid"] or 0

    await update.message.reply_text(
        "Resumo do bot:\n\n"
        f"Usuários aprovados: {total}\n"
        f"Com client_uid salvo: {com_client_uid}\n"
        f"Sem client_uid: {total - com_client_uid}"
    )


async def usuario(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Use assim:\n"
            "/usuario email@exemplo.com\n"
            "ou\n/usuario 123456789\n"
            "ou\n/usuario client_uid"
        )
        return

    valor = context.args[0].strip().lower()
    user = await asyncio.to_thread(buscar_usuario_aprovado, valor)
    if not user:
        await update.message.reply_text("Usuário não encontrado no banco.")
        return

    texto = (
        "Usuário aprovado:\n\n"
        f"Telegram ID: {user['telegram_id']}\n"
        f"E-mail: {user['email']}\n"
        f"Client UID: {user['client_uid'] or 'não salvo'}\n"
        f"Aprovado em: {user['aprovado_em']}"
    )

    if user["client_uid"]:
        relatorio = await asyncio.to_thread(buscar_relatorio_cliente, user["client_uid"])
        if relatorio:
            saldo = BALANCE_RANGES.get(relatorio.get("client_balance"), "indisponível")
            deposito = "sim" if relatorio.get("ftd_received") else "não"
            status = relatorio.get("client_status") or "indisponível"
            texto += (
                "\n\nRelatório Exness:\n"
                f"Primeiro depósito: {deposito}\n"
                f"Faixa de saldo: {saldo}\n"
                f"Status: {status}"
            )

    reply_markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "Chamar no Telegram",
            url=f"tg://user?id={user['telegram_id']}"
        )
    ]])

    await update.message.reply_text(texto, reply_markup=reply_markup)


async def liberar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return
    if len(context.args) < 2 or not context.args[0].isdigit() or not normalize_email(context.args[1]):
        await update.message.reply_text("Use /liberar TELEGRAM_ID email@exemplo.com [client_uid].")
        return
    telegram_id = int(context.args[0])
    email = normalize_email(context.args[1])
    uid = context.args[2].strip() if len(context.args) > 2 else None
    try:
        await asyncio.to_thread(aprovar_usuario, telegram_id, email, uid)
    except vip_store.AccountAlreadyLinked as exc:
        await update.message.reply_text(str(exc))
        return
    await vip.record(telegram_id, 'aprovado_manual', str(update.update_id))
    try:
        link = await vip.generate_invite(context.bot, telegram_id)
        await context.bot.send_message(chat_id=telegram_id,
            text="✅ Acesso aprovado! Toque abaixo e solicite sua entrada no VIP. O bot confirma o Telegram aprovado. O convite vale por 24 horas.",
            reply_markup=teclado_entrar_canal(link))
        await vip.record(telegram_id, 'convite_entregue')
        await update.message.reply_text(f"Usuário {telegram_id} aprovado e convite enviado.")
    except TelegramError:
        await update.message.reply_text(f"Usuário {telegram_id} aprovado. O convite não foi entregue; peça que ele use /convite no privado do bot.")


async def depositos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    usuarios = await asyncio.to_thread(listar_client_uids)
    if not usuarios:
        await update.message.reply_text("Nenhum usuário com client_uid salvo ainda.")
        return

    await update.message.reply_text("Consultando relatório de clientes na Exness. Pode levar alguns segundos...")

    relatorios, erro = await asyncio.to_thread(buscar_relatorios_clientes_por_uid, [user["client_uid"] for user in usuarios])

    com_deposito = sum(1 for relatorio in relatorios.values() if relatorio.get("ftd_received"))
    sem_deposito = sum(1 for relatorio in relatorios.values() if not relatorio.get("ftd_received"))
    sem_relatorio = len(usuarios) - len(relatorios)

    mensagem = (
        "Depósitos dos usuários com client_uid:\n\n"
        f"Consultados: {len(usuarios)}\n"
        f"Encontrados no relatório: {len(relatorios)}\n"
        f"Com primeiro depósito: {com_deposito}\n"
        f"Sem primeiro depósito: {sem_deposito}\n"
        f"Sem relatório/erro: {sem_relatorio}"
    )

    if erro:
        mensagem += f"\n\nErro retornado pela consulta:\n{erro}"

    await update.message.reply_text(mensagem)


async def saldos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    usuarios = await asyncio.to_thread(listar_client_uids)
    if not usuarios:
        await update.message.reply_text("Nenhum usuário com client_uid salvo ainda.")
        return

    await update.message.reply_text("Consultando faixas de saldo dos clientes na Exness...")

    relatorios, erro = await asyncio.to_thread(buscar_relatorios_clientes_por_uid, [user["client_uid"] for user in usuarios])
    encontrados = list(relatorios.values())
    sem_relatorio = len(usuarios) - len(encontrados)

    saldo, saldo_sem_info = contar_faixas(encontrados, "client_balance")
    equity, equity_sem_info = contar_faixas(encontrados, "client_equity")
    depositos_total, depositos_sem_info = contar_faixas(encontrados, "deposit_amount")
    primeiro_deposito, primeiro_deposito_sem_info = contar_faixas(encontrados, "ftd_amount")

    linhas = [
        "Faixas dos clientes Exness:\n",
        f"Consultados: {len(usuarios)}",
        f"Encontrados no relatório: {len(encontrados)}",
        f"Sem relatório/erro: {sem_relatorio}",
    ]

    linhas.extend(formatar_contagem_faixas("Saldo", saldo, saldo_sem_info))
    linhas.extend(formatar_contagem_faixas("Equity", equity, equity_sem_info))
    linhas.extend(formatar_contagem_faixas("Depósito total", depositos_total, depositos_sem_info))
    linhas.extend(formatar_contagem_faixas("Primeiro depósito", primeiro_deposito, primeiro_deposito_sem_info))

    if erro:
        linhas.append(f"\nErro retornado pela consulta:\n{erro}")

    await update.message.reply_text("\n".join(linhas))


async def verificar_parceiros(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    usuarios = await asyncio.to_thread(listar_usuarios_aprovados)
    if not usuarios:
        await update.message.reply_text("Nenhum usuário aprovado encontrado no banco.")
        return

    limite = None
    if context.args and context.args[0].isdigit():
        limite = max(1, int(context.args[0]))
        usuarios = usuarios[:limite]

    await update.message.reply_text(
        f"Verificando vínculo de {len(usuarios)} usuários na Exness. Pode levar alguns minutos..."
    )

    vinculados = 0
    nao_vinculados = []
    erros = []

    for usuario in usuarios:
        status, dados = await asyncio.to_thread(verificar_status_afiliacao, usuario["email"])

        if status == "vinculado":
            vinculados += 1
            client_uid = dados.get("client_uid") if dados else None
            if client_uid and client_uid != usuario.get("client_uid"):
                await asyncio.to_thread(aprovar_usuario, usuario["telegram_id"], usuario["email"], client_uid)
        elif status == "nao_vinculado":
            nao_vinculados.append(usuario)
        else:
            erros.append(usuario)

    linhas = [
        "Verificação de parceiros:\n",
        f"Total verificado: {len(usuarios)}",
        f"Ainda vinculados: {vinculados}",
        f"Não vinculados: {len(nao_vinculados)}",
        f"Erro/API: {len(erros)}",
    ]

    if nao_vinculados:
        linhas.append("\nPossíveis não vinculados:")
        for usuario in nao_vinculados[:15]:
            linhas.append(f"- {usuario['email']} ({usuario['telegram_id']})")
        if len(nao_vinculados) > 15:
            linhas.append(f"... e mais {len(nao_vinculados) - 15}")

    if erros:
        linhas.append("\nInconclusivos por erro/API:")
        for usuario in erros[:10]:
            linhas.append(f"- {usuario['email']} ({usuario['telegram_id']})")
        if len(erros) > 10:
            linhas.append(f"... e mais {len(erros) - 10}")

    botoes = []
    for usuario in nao_vinculados[:10]:
        botoes.append([
            InlineKeyboardButton(
                f"Chamar {usuario['email']}",
                url=f"tg://user?id={usuario['telegram_id']}"
            )
        ])

    reply_markup = InlineKeyboardMarkup(botoes) if botoes else None
    await update.message.reply_text("\n".join(linhas), reply_markup=reply_markup)


async def financeiro(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    await update.message.reply_text("Consultando financeiro da sua conta de parceiro...")

    dados, erro = await asyncio.to_thread(buscar_financeiro_parceiro)
    if erro:
        await update.message.reply_text(f"Não consegui buscar o financeiro da conta.\n\nErro:\n{erro}")
        return

    if not dados:
        await update.message.reply_text("A Exness não retornou dados financeiros para sua conta.")
        return

    wallet_total = dados["wallet_total"]
    contas = dados["wallet_accounts"]
    rewards = dados["rewards"]

    saldo_total = wallet_total.get("summary_equity", {})
    rebates = wallet_total.get("reserved_rebates", {})
    totals = rewards.get("totals", {})
    ultimas_recompensas = rewards.get("data", [])

    linhas = [
        "Financeiro da conta Exness:\n",
        f"Saldo total: {formatar_usd(saldo_total.get('amount'))} {saldo_total.get('currency') or ''}".strip(),
        f"Rebates reservados: {formatar_usd(rebates.get('amount'))} {rebates.get('currency') or ''}".strip(),
        "\nRecompensas creditadas:",
        f"Total de registros: {totals.get('count') or 0}",
        f"Volume total: {formatar_numero(totals.get('volume_mln_usd'))} mln USD",
        f"Recompensas totais: {formatar_usd(totals.get('reward_usd'))}",
        f"Ordens: {totals.get('orders_count') or 0}",
    ]

    if contas:
        linhas.append("\nCarteiras:")
        for conta in contas[:5]:
            nome = conta.get("name") or conta.get("id") or "Conta"
            moeda = conta.get("currency") or ""
            linhas.append(
                f"{nome}: {formatar_usd(conta.get('balance'))} {moeda}".strip()
            )

    if ultimas_recompensas:
        linhas.append("\nÚltimas recompensas:")

    for item in ultimas_recompensas[:5]:
        linhas.append(
            "\n"
            f"{item.get('reward_date') or item.get('reward_datetime')}\n"
            f"Cliente: {item.get('client_uid') or 'indisponível'}\n"
            f"Conta parceira: {item.get('partner_account') or 'indisponível'}\n"
            f"Recompensa: {formatar_usd(item.get('reward_usd'))}"
        )

    await update.message.reply_text("\n".join(linhas))


async def leads_pendentes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    leads = await asyncio.to_thread(listar_leads_pendentes)
    bloqueados = await asyncio.to_thread(contar_leads_bloqueados)
    nao_aprovados = sum(1 for lead in leads if not lead["aprovado"])
    aprovados_sem_entrada = sum(
        1
        for lead in leads
        if lead["aprovado"] and not lead["entrou_canal_at"]
    )
    sairam_do_canal = sum(
        1
        for lead in leads
        if lead["aprovado"] and lead["saiu_canal_at"]
    )
    com_email = sum(1 for lead in leads if lead["ultimo_email"])
    clicaram_ja_criei = sum(1 for lead in leads if lead["ja_criei_at"])

    await update.message.reply_text(
        "Leads pendentes:\n\n"
        f"Total para reativar: {len(leads)}\n"
        f"Não aprovados/cadastro incompleto: {nao_aprovados}\n"
        f"Aprovados que ainda não entraram no canal: {aprovados_sem_entrada}\n"
        f"Aprovados que saíram do canal: {sairam_do_canal}\n"
        f"Já enviaram e-mail alguma vez: {com_email}\n"
        f"Clicaram em 'Já criei': {clicaram_ja_criei}\n"
        f"Bloquearam o bot: {bloqueados}\n\n"
        "Leads que bloquearam o bot não entram nos próximos disparos.\n\n"
        "Para enviar mensagem:\n"
        "/reativar_pendentes sua mensagem aqui"
    )


async def reativar_pendentes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    mensagem = texto_depois_do_comando(update)
    leads = await asyncio.to_thread(listar_leads_pendentes)

    if not mensagem:
        await update.message.reply_text(
            "Use assim:\n"
            "/reativar_pendentes sua mensagem aqui\n\n"
            f"Leads pendentes agora: {len(leads)}"
        )
        return

    if not leads:
        await update.message.reply_text("Nenhum lead pendente encontrado.")
        return

    await update.message.reply_text(f"Enviando reativação para {len(leads)} leads pendentes...")

    enviados = 0
    falhas = 0
    aprovados_com_convite = 0

    for lead in leads:
        telegram_id = lead["telegram_id"]
        reply_markup = teclado_cta_exness()
        texto = mensagem

        if lead["aprovado"]:
            texto = f"{mensagem}\n\nSeu acesso já está aprovado. Receba seu convite abaixo."
            reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Receber convite do VIP", callback_data="receber_convite_canal")]])
            try:
                link = await vip.generate_invite(context.bot, telegram_id)
                reply_markup = teclado_entrar_canal(link)
                texto = (
                    f"{mensagem}\n\n"
                    "Seu acesso já está aprovado. Entre no canal pelo botão abaixo."
                )
                aprovados_com_convite += 1
            except Exception:
                print('Convite de reativação indisponível; botão de recuperação mantido.')

        try:
            await enviar_telegram(context.bot.send_message,
                chat_id=telegram_id,
                text=texto,
                reply_markup=reply_markup
            )
            await asyncio.to_thread(registrar_lead_reativado, telegram_id)
            enviados += 1
            await asyncio.sleep(0.05)
        except TelegramError as e:
            print(f"Erro ao enviar reativação para {telegram_id}: {e}")
            if erro_bot_bloqueado(e):
                await asyncio.to_thread(registrar_bot_bloqueado, telegram_id)
            falhas += 1

    await update.message.reply_text(
        "Reativação concluída:\n\n"
        f"Enviadas: {enviados}\n"
        f"Falhas: {falhas}\n"
        f"Convites gerados para aprovados: {aprovados_com_convite}"
    )


async def mensagem_leads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    mensagem = texto_depois_do_comando(update)

    if not mensagem:
        await update.message.reply_text(
            "Ok. Agora envie a mensagem exatamente como você quer que os leads recebam.\n\n"
            "Pode ser texto, ou uma imagem com legenda."
        )
        context.application.bot_data[f"aguardando_mensagem_leads:{update.effective_user.id}"] = True
        return

    await criar_previa_mensagem_leads(update, context, conteudo_texto(mensagem))


async def criar_previa_mensagem_leads(update: Update, context: ContextTypes.DEFAULT_TYPE, conteudo):
    leads = await asyncio.to_thread(listar_todos_leads)

    if not leads:
        await update.message.reply_text("Nenhum lead encontrado no banco.")
        return

    admin_id = update.effective_user.id
    context.application.bot_data[f"mensagem_leads_pendente:{admin_id}"] = conteudo

    await update.message.reply_text("Prévia da mensagem que os leads vão receber:")
    await enviar_conteudo(context.bot, admin_id, conteudo)
    await update.message.reply_text(
        f"Total de leads que vão receber: {len(leads)}\n\n"
        "Se estiver tudo certo, envie:\n"
        "/confirmar_mensagem_leads\n\n"
        "Para cancelar, envie:\n"
        "/cancelar_mensagem_leads"
    )


async def confirmar_mensagem_leads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    admin_id = update.effective_user.id
    chave = f"mensagem_leads_pendente:{admin_id}"
    conteudo = context.application.bot_data.pop(chave, None)
    leads = await asyncio.to_thread(listar_todos_leads)

    if not conteudo:
        await update.message.reply_text(
            "Não existe mensagem pendente para confirmar.\n\n"
            "Crie uma prévia primeiro:\n"
            "/mensagem_leads sua mensagem aqui"
        )
        return

    if not leads:
        context.application.bot_data.pop(chave, None)
        await update.message.reply_text("Nenhum lead encontrado no banco.")
        return

    await update.message.reply_text(f"Confirmado. Enviando mensagem para {len(leads)} leads...")

    enviados = 0
    falhas = 0

    for lead in leads:
        telegram_id = lead["telegram_id"]
        try:
            await enviar_conteudo(context.bot, telegram_id, conteudo)
            await asyncio.to_thread(registrar_lead_reativado, telegram_id)
            enviados += 1
            await asyncio.sleep(0.05)
        except TelegramError as e:
            print(f"Erro ao enviar mensagem para {telegram_id}: {e}")
            if erro_bot_bloqueado(e):
                await asyncio.to_thread(registrar_bot_bloqueado, telegram_id)
            falhas += 1

    await update.message.reply_text(
        "Envio para leads concluído:\n\n"
        f"Enviadas: {enviados}\n"
        f"Falhas: {falhas}"
    )


async def cancelar_mensagem_leads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    admin_id = update.effective_user.id
    chave = f"mensagem_leads_pendente:{admin_id}"
    chave_aguardando = f"aguardando_mensagem_leads:{admin_id}"
    conteudo = context.application.bot_data.pop(chave, None)
    aguardando = context.application.bot_data.pop(chave_aguardando, None)

    if not conteudo and not aguardando:
        await update.message.reply_text("Não havia mensagem pendente para cancelar.")
        return

    await update.message.reply_text("Mensagem para todos os leads cancelada.")


async def mensagem_sem_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    mensagem = texto_depois_do_comando(update)

    if not mensagem:
        await update.message.reply_text(
            "Ok. Agora envie a mensagem exatamente como você quer que os usuários sem depósito recebam.\n\n"
            "Pode ser texto, ou uma imagem com legenda."
        )
        context.application.bot_data[f"aguardando_mensagem_sem_deposito:{update.effective_user.id}"] = True
        return

    await criar_previa_mensagem_sem_deposito(update, context, conteudo_texto(mensagem))


async def criar_previa_mensagem_sem_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE, conteudo):
    if conteudo_vazio(conteudo):
        await update.message.reply_text("Mensagem vazia. Envie o texto ou a imagem novamente com /mensagem_sem_deposito.")
        return

    await update.message.reply_text("Consultando usuários sem primeiro depósito na Exness...")

    usuarios, total, encontrados, erro = await asyncio.to_thread(buscar_usuarios_sem_primeiro_deposito)

    if not usuarios:
        texto = (
            "Nenhum usuário sem primeiro depósito encontrado.\n\n"
            f"Consultados: {total}\n"
            f"Encontrados no relatório: {encontrados}\n"
            f"Sem relatório/erro: {total - encontrados}"
        )
        if erro:
            texto += f"\n\nErro retornado pela consulta:\n{erro}"
        await update.message.reply_text(texto)
        return

    admin_id = update.effective_user.id
    context.application.bot_data[f"mensagem_sem_deposito_pendente:{admin_id}"] = {
        "conteudo": conteudo,
        "usuarios": usuarios,
        "total": total,
        "encontrados": encontrados,
        "erro": erro,
    }

    await update.message.reply_text("Prévia da mensagem que os usuários sem depósito vão receber:")
    await enviar_conteudo(context.bot, admin_id, conteudo)

    texto = (
        f"Total que vai receber: {len(usuarios)}\n"
        f"Consultados: {total}\n"
        f"Encontrados no relatório: {encontrados}\n"
        f"Sem relatório/erro: {total - encontrados}\n\n"
        "Se estiver tudo certo, envie:\n"
        "/confirmar_mensagem_sem_deposito\n\n"
        "Para cancelar, envie:\n"
        "/cancelar_mensagem_sem_deposito"
    )
    if erro:
        texto += f"\n\nErro retornado pela consulta:\n{erro}"

    await update.message.reply_text(texto)


async def confirmar_mensagem_sem_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    admin_id = update.effective_user.id
    chave = f"mensagem_sem_deposito_pendente:{admin_id}"
    pendente = context.application.bot_data.pop(chave, None)

    if not pendente:
        await update.message.reply_text(
            "Não existe mensagem sem depósito pendente para confirmar.\n\n"
            "Crie uma prévia primeiro:\n"
            "/mensagem_sem_deposito sua mensagem aqui"
        )
        return

    conteudo = pendente["conteudo"]
    usuarios = pendente["usuarios"]

    if not usuarios:
        context.application.bot_data.pop(chave, None)
        await update.message.reply_text("Nenhum usuário sem depósito encontrado.")
        return

    await update.message.reply_text(f"Confirmado. Enviando mensagem para {len(usuarios)} usuários sem depósito...")

    enviados = 0
    falhas = 0

    for usuario in usuarios:
        telegram_id = usuario["telegram_id"]
        try:
            await enviar_conteudo(context.bot, telegram_id, conteudo)
            await asyncio.to_thread(registrar_lead_reativado, telegram_id)
            enviados += 1
            await asyncio.sleep(0.05)
        except TelegramError as e:
            print(f"Erro ao enviar mensagem sem depósito para {telegram_id}: {e}")
            if erro_bot_bloqueado(e):
                await asyncio.to_thread(registrar_bot_bloqueado, telegram_id)
            falhas += 1

    await update.message.reply_text(
        "Envio para usuários sem depósito concluído:\n\n"
        f"Enviadas: {enviados}\n"
        f"Falhas: {falhas}"
    )


async def cancelar_mensagem_sem_deposito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    admin_id = update.effective_user.id
    chave = f"mensagem_sem_deposito_pendente:{admin_id}"
    chave_aguardando = f"aguardando_mensagem_sem_deposito:{admin_id}"
    conteudo = context.application.bot_data.pop(chave, None)
    aguardando = context.application.bot_data.pop(chave_aguardando, None)

    if not conteudo and not aguardando:
        await update.message.reply_text("Não havia mensagem sem depósito pendente para cancelar.")
        return

    await update.message.reply_text("Mensagem para usuários sem depósito cancelada.")


async def mensagem_lead(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Use assim:\n"
            "/mensagem_lead 123456789 sua mensagem aqui"
        )
        return

    mensagem = texto_depois_do_comando(update)
    partes = mensagem.split(maxsplit=1)
    telegram_id_texto = context.args[0].strip()

    if not telegram_id_texto.isdigit():
        await update.message.reply_text("Telegram ID inválido. Use apenas números.")
        return

    if len(partes) < 2:
        await update.message.reply_text(
            "Ok. Agora envie a mensagem que você quer mandar para esse lead.\n\n"
            f"Telegram ID: {telegram_id_texto}\n\n"
            "Pode ser texto, ou uma imagem com legenda."
        )
        context.application.bot_data[f"aguardando_mensagem_lead:{update.effective_user.id}"] = int(telegram_id_texto)
        return

    telegram_id_texto = partes[0].strip()
    mensagem = partes[1].strip()

    if not telegram_id_texto.isdigit():
        await update.message.reply_text("Telegram ID inválido. Use apenas números.")
        return

    if not mensagem:
        await update.message.reply_text("Escreva a mensagem depois do Telegram ID.")
        return

    telegram_id = int(telegram_id_texto)

    await enviar_mensagem_lead_individual(update, context, telegram_id, conteudo_texto(mensagem))


async def enviar_mensagem_lead_individual(update: Update, context: ContextTypes.DEFAULT_TYPE, telegram_id: int, conteudo):
    if conteudo_vazio(conteudo):
        await update.message.reply_text("Escreva a mensagem que deseja enviar.")
        return

    try:
        await enviar_conteudo(context.bot, telegram_id, conteudo)
        await asyncio.to_thread(safe_support_outgoing, telegram_id, conteudo)
        await asyncio.to_thread(registrar_lead_reativado, telegram_id)
        await update.message.reply_text(f"Mensagem enviada para {telegram_id}.")
    except TelegramError as e:
        if erro_bot_bloqueado(e):
            await asyncio.to_thread(registrar_bot_bloqueado, telegram_id)
        await update.message.reply_text(
            "Não consegui enviar a mensagem.\n\n"
            f"Telegram ID: {telegram_id}\n"
            f"Erro: {e}"
        )


async def responder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Use assim:\n"
            "/responder 123456789 sua mensagem aqui"
        )
        return

    mensagem = texto_depois_do_comando(update)
    partes = mensagem.split(maxsplit=1)
    telegram_id_texto = context.args[0].strip()

    if not telegram_id_texto.isdigit():
        await update.message.reply_text("Telegram ID inválido. Use apenas números.")
        return

    if len(partes) < 2:
        await update.message.reply_text(
            "Ok. Agora envie a resposta que você quer mandar para essa pessoa.\n\n"
            f"Telegram ID: {telegram_id_texto}\n\n"
            "Pode ser texto, ou uma imagem com legenda."
        )
        context.application.bot_data[f"aguardando_resposta_usuario:{update.effective_user.id}"] = int(telegram_id_texto)
        return

    mensagem = partes[1].strip()
    if not mensagem:
        await update.message.reply_text("Escreva a mensagem depois do Telegram ID.")
        return

    await enviar_resposta_usuario(update, context, int(telegram_id_texto), conteudo_texto(mensagem))


async def enviar_resposta_usuario(update: Update, context: ContextTypes.DEFAULT_TYPE, telegram_id: int, conteudo):
    if conteudo_vazio(conteudo):
        await update.message.reply_text("Escreva a resposta que deseja enviar.")
        return

    try:
        await enviar_conteudo(context.bot, telegram_id, conteudo)
        await asyncio.to_thread(safe_support_outgoing, telegram_id, conteudo)
        await asyncio.to_thread(registrar_lead_reativado, telegram_id)
        await update.message.reply_text(f"Resposta enviada para {telegram_id}.")
    except TelegramError as e:
        if erro_bot_bloqueado(e):
            await asyncio.to_thread(registrar_bot_bloqueado, telegram_id)
        await update.message.reply_text(
            "Não consegui enviar a resposta.\n\n"
            f"Telegram ID: {telegram_id}\n"
            f"Erro: {e}"
        )


async def top_clientes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    limite = 10
    if context.args and context.args[0].isdigit():
        limite = max(1, min(int(context.args[0]), 20))

    await update.message.reply_text("Montando ranking de clientes por recompensa...")

    clientes, totals, erro = await asyncio.to_thread(buscar_top_clientes, limit=limite)
    if erro:
        await update.message.reply_text(f"Não consegui buscar o ranking.\n\nErro:\n{erro}")
        return

    if not clientes:
        await update.message.reply_text("Nenhuma recompensa encontrada para montar o ranking.")
        return

    usuarios_por_uid = await asyncio.to_thread(mapear_usuarios_por_client_uid, [cliente["client_uid"] for cliente in clientes])

    linhas = [
        f"Top {len(clientes)} clientes por recompensa:\n",
        f"Recompensas totais: {formatar_usd(totals.get('reward_usd'))}",
        f"Volume total: {formatar_numero(totals.get('volume_mln_usd'))} mln USD",
        f"Ordens: {totals.get('orders_count') or 0}",
    ]

    for posicao, cliente in enumerate(clientes, start=1):
        linhas.append(
            "\n"
            f"{posicao}. {cliente['client_uid']}\n"
            f"Recompensa: {formatar_usd(cliente['reward_usd'])}\n"
            f"Volume: {formatar_numero(cliente['volume_mln_usd'])} mln USD\n"
            f"Ordens: {cliente['orders_count']}\n"
            f"Registros: {cliente['registros']}"
        )

    botoes = []
    for posicao, cliente in enumerate(clientes, start=1):
        usuario = usuarios_por_uid.get(cliente["client_uid"])
        if not usuario:
            continue

        botoes.append([
            InlineKeyboardButton(
                f"Chamar #{posicao} no Telegram",
                url=f"tg://user?id={usuario['telegram_id']}"
            )
        ])

    reply_markup = InlineKeyboardMarkup(botoes) if botoes else None
    await update.message.reply_text("\n".join(linhas), reply_markup=reply_markup)


async def recompensas_hoje(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return

    await update.message.reply_text("Consultando recompensas de hoje...")

    rewards, totals, erro = await asyncio.to_thread(buscar_recompensas_hoje)
    if erro:
        await update.message.reply_text(f"Não consegui buscar as recompensas de hoje.\n\nErro:\n{erro}")
        return

    hoje = date.today().isoformat()
    total_reward = totals.get("reward_usd")
    total_volume = totals.get("volume_mln_usd")
    total_orders = totals.get("orders_count")

    if total_reward is None:
        total_reward = sum(float(item.get("reward_usd") or 0) for item in rewards)
    if total_volume is None:
        total_volume = sum(float(item.get("volume_mln_usd") or 0) for item in rewards)
    if total_orders is None:
        total_orders = sum(int(item.get("orders_count") or 0) for item in rewards)

    linhas = [
        f"Recompensas de hoje ({hoje}):\n",
        f"Registros: {len(rewards)}",
        f"Recompensas: {formatar_usd(total_reward)}",
        f"Volume: {formatar_numero(total_volume)} mln USD",
        f"Ordens: {total_orders}",
    ]

    if rewards:
        linhas.append("\nÚltimas recompensas:")

    for item in rewards[:8]:
        linhas.append(
            "\n"
            f"{item.get('reward_date') or item.get('reward_datetime')}\n"
            f"Cliente: {item.get('client_uid') or 'indisponível'}\n"
            f"Recompensa: {formatar_usd(item.get('reward_usd'))}\n"
            f"Volume: {formatar_numero(item.get('volume_mln_usd'))} mln USD"
        )

    await update.message.reply_text("\n".join(linhas))


async def acompanhar_entrada_canal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    evento = update.chat_member
    if not evento or evento.chat.id != CANAL_ID:
        return

    user = evento.new_chat_member.user
    if user.is_bot:
        return

    before = member_is_present(evento.old_chat_member)
    after = member_is_present(evento.new_chat_member)
    if after and not before:
        await asyncio.to_thread(registrar_lead_entrou_canal, user)
        await vip.record(user.id, 'entrada_confirmada', str(update.update_id))
    elif before and not after:
        await asyncio.to_thread(registrar_lead_saiu_canal, user)
        await vip.record(user.id, 'saida_confirmada', str(update.update_id))


async def processar_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    admin_id = update.effective_user.id if update.effective_user else None
    texto = ""
    if update.message:
        texto = (update.message.text or update.message.caption or "").strip()

    if admin_id in ADMIN_IDS:
        chave_leads = f"aguardando_mensagem_leads:{admin_id}"
        if context.application.bot_data.pop(chave_leads, None):
            conteudo = conteudo_da_mensagem(update)
            if conteudo_vazio(conteudo):
                await update.message.reply_text("Mensagem vazia. Envie o texto ou a imagem novamente com /mensagem_leads.")
                return
            await criar_previa_mensagem_leads(update, context, conteudo)
            return

        chave_sem_deposito = f"aguardando_mensagem_sem_deposito:{admin_id}"
        if context.application.bot_data.pop(chave_sem_deposito, None):
            conteudo = conteudo_da_mensagem(update)
            if conteudo_vazio(conteudo):
                await update.message.reply_text(
                    "Mensagem vazia. Envie novamente com /mensagem_sem_deposito."
                )
                return
            await criar_previa_mensagem_sem_deposito(update, context, conteudo)
            return

        chave_lead = f"aguardando_mensagem_lead:{admin_id}"
        telegram_id = context.application.bot_data.pop(chave_lead, None)
        if telegram_id:
            conteudo = conteudo_da_mensagem(update)
            if conteudo_vazio(conteudo):
                await update.message.reply_text("Mensagem vazia. Envie novamente com /mensagem_lead ID.")
                return
            await enviar_mensagem_lead_individual(update, context, telegram_id, conteudo)
            return

        chave_resposta = f"aguardando_resposta_usuario:{admin_id}"
        telegram_id = context.application.bot_data.pop(chave_resposta, None)
        if telegram_id:
            conteudo = conteudo_da_mensagem(update)
            if conteudo_vazio(conteudo):
                await update.message.reply_text("Mensagem vazia. Envie novamente com /responder ID.")
                return
            await enviar_resposta_usuario(update, context, telegram_id, conteudo)
            return

    if update.message and update.message.photo:
        if update.effective_user and not admin_autorizado(update):
            await avisar_admins_mensagem_usuario(context, update.effective_user, conteudo_da_mensagem(update), message_id=update.message.message_id, private_chat=update.effective_chat.type == "private")
            await responder_aviso_atendimento(update)
            return

        await update.message.reply_text(
            "Envie um texto com e-mail, ou use /mensagem_leads para preparar um disparo com imagem."
        )
        return

    await receber_id(update, context)


async def receber_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await vip.receive(update, context)


# ---------------- MAIN ----------------
def garantir_instancia_unica():
    global lock_file
    lock_path = "/tmp/bot_felipe_exness.lock"
    lock_file = open(lock_path, "a+")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("ERRO: o bot ja esta rodando nesta maquina. Encerre a outra instancia antes de iniciar outra.")
        sys.exit(1)
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()


async def funil(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return
    if context.args and (not context.args[0].isdigit() or not 1 <= int(context.args[0]) <= 365):
        await update.message.reply_text('Use /funil [dias], de 1 a 365. O padrão é 30 dias.')
        return
    days = int(context.args[0]) if context.args else 30
    data = await asyncio.to_thread(vip_store.funnel, days)
    counts = data['counts']
    lines = [f'Cadastro VIP — últimos {days} dias',
             'Coorte: pessoas que iniciaram no período.',
             f"Iniciaram: {counts['started'] or 0}", f"Enviaram e-mail: {counts['email'] or 0}",
             f"Aprovados: {counts['approved'] or 0}", f"Com registro atual de presença: {counts['entered'] or 0}",
             '\nAprovações manuais e registros antigos podem pular etapas.',
             f"\nEventos da nova versão registrados desde: {data['since'] or 'nenhum evento ainda'}",
             'Abaixo: pessoas distintas por origem e ação, observadas no período.']
    labels = {'menu': 'abriram menu', 'cadastro_orientacao': 'abriram orientações de cadastro',
              'email_enviado': 'enviaram e-mail', 'vinculo_erro': 'consulta inconclusiva',
              'vinculo_nao_vinculado': 'sem vínculo confirmado', 'aprovado': 'aprovados automaticamente',
              'aprovado_manual': 'aprovados manualmente', 'convite_entregue': 'receberam convite',
              'entrada_confirmada': 'entraram', 'suporte_aberto': 'pediram suporte',
              'saida_confirmada': 'saíram', 'conta_ja_cadastrada': 'conta já cadastrada'}
    for row in data['events']:
        lines.append(f"{row['source']} · {labels.get(row['kind'], row['kind'])}: {row['people']}")
    text = '\n'.join(lines)
    while text:
        if len(text) <= 4000:
            await update.message.reply_text(text)
            break
        split = text.rfind('\n', 0, 4000)
        await update.message.reply_text(text[:split])
        text = text[split + 1:]


async def origens(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await exigir_admin(update):
        return
    sources = context.args or ['instagram', 'youtube', 'tiktok']
    if len(sources) > 10 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,60}', value) for value in sources):
        await update.message.reply_text('Use /origens campanha, com letras, números, _ ou -, até 60 caracteres por origem e até 10 origens.')
        return
    username = (await context.bot.get_me()).username
    lines = ['Compartilhe estes links nas campanhas para identificar novos acessos:']
    lines.extend(f'{source}: https://t.me/{username}?start=src_{source}' for source in sources)
    lines.append('\nConsulte os resultados com /funil. A origem só é registrada quando a pessoa inicia o bot pelo link.')
    await update.message.reply_text('\n\n'.join(lines), disable_web_page_preview=True)


def admin_background(callback, campaign=False):
    async def dispatch(update, context):
        if not await exigir_admin(update):
            return
        jobs = context.application.bot_data.setdefault('admin_jobs', {})
        key = 'campaign' if campaign else (update.effective_user.id, callback.__name__)
        if key in jobs:
            await update.effective_message.reply_text('Essa operação já está em andamento. Aguarde o resultado nesta conversa.')
            return
        async def run():
            try:
                await callback(update, context)
            finally:
                jobs.pop(key, None)
        jobs[key] = context.application.create_task(run(), update=update)
    return dispatch


def private_callback(callback):
    async def dispatch(update, context):
        if not update.effective_chat or update.effective_chat.type != 'private':
            await update.callback_query.answer('Abra a conversa privada com o bot para continuar.')
            return
        await callback(update, context)
    return dispatch


async def erro_global(update, context):
    print('[bot] Operação interrompida:', type(context.error).__name__)
    if update and update.effective_chat and update.effective_chat.type == 'private' and update.effective_message:
        try:
            await update.effective_message.reply_text('Não consegui concluir essa operação agora. Tente /start para retomar ou /suporte para pedir ajuda.')
        except TelegramError:
            pass


async def configurar_menu(app):
    comandos_usuario = [
        BotCommand("start", "Abrir menu principal"),
        BotCommand("convite", "Receber convite do canal"),
        BotCommand("suporte", "Falar com suporte"),
        BotCommand("orientacoes", "Receber orientações opcionais"),
        BotCommand("pausar_orientacoes", "Pausar orientações opcionais"),
        BotCommand("parar_orientacoes", "Sair das orientações opcionais"),
    ]
    comandos_admin = [
        BotCommand("start", "Iniciar verificação"),
        BotCommand("meu_id", "Mostrar seu Telegram ID"),
        BotCommand("resumo", "Resumo de usuários aprovados"),
        BotCommand("funil", "Cadastro, aprovação e entrada por origem"),
        BotCommand("origens", "Links para identificar suas campanhas"),
        BotCommand("usuario", "Consultar usuário por e-mail ou ID"),
        BotCommand("liberar", "Liberar usuário manualmente"),
        BotCommand("depositos", "Contar usuários com depósito"),
        BotCommand("saldos", "Faixas de saldo dos clientes"),
        BotCommand("verificar_parceiros", "Verificar vínculos Exness"),
        BotCommand("financeiro", "Financeiro da conta parceira"),
        BotCommand("top_clientes", "Ranking por recompensa"),
        BotCommand("recompensas_hoje", "Recompensas de hoje"),
        BotCommand("leads_pendentes", "Contar leads pendentes"),
        BotCommand("reativar_pendentes", "Enviar mensagem para leads pendentes"),
        BotCommand("mensagem_leads", "Prévia antes de enviar para todos"),
        BotCommand("confirmar_mensagem_leads", "Confirmar envio para todos"),
        BotCommand("cancelar_mensagem_leads", "Cancelar envio para todos"),
        BotCommand("mensagem_sem_deposito", "Prévia para usuários sem depósito"),
        BotCommand("confirmar_mensagem_sem_deposito", "Confirmar envio sem depósito"),
        BotCommand("cancelar_mensagem_sem_deposito", "Cancelar envio sem depósito"),
        BotCommand("mensagem_lead", "Enviar para 1 lead por ID"),
        BotCommand("responder", "Responder uma pessoa pelo bot"),
    ]

    await app.bot.set_my_commands(
        comandos_usuario,
        scope=BotCommandScopeDefault()
    )

    for admin_id in ADMIN_IDS:
        await app.bot.set_my_commands(
            comandos_admin,
            scope=BotCommandScopeChat(chat_id=admin_id)
        )


def build_application():
    app = ApplicationBuilder().token(TOKEN).post_init(iniciar_integracoes).post_shutdown(parar_integracoes).build()
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, journey_pause_incoming), group=-2)
    app.add_handler(CallbackQueryHandler(journey_pause_incoming), group=-2)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~(filters.TEXT | filters.PHOTO | filters.COMMAND), support_unsupported), group=-1)
    commands = {
        'start': start, 'convite': convite_canal, 'suporte': suporte,
        'orientacoes': orientacoes, 'pausar_orientacoes': pausar_orientacoes,
        'parar_orientacoes': parar_orientacoes, 'meu_id': meu_id, 'admin': admin,
        'resumo': resumo, 'liberar': liberar, 'leads_pendentes': leads_pendentes,
        'mensagem_leads': mensagem_leads, 'cancelar_mensagem_leads': cancelar_mensagem_leads,
        'cancelar_mensagem_sem_deposito': cancelar_mensagem_sem_deposito,
        'mensagem_lead': mensagem_lead, 'responder': responder,
        'funil': funil, 'origens': origens,
    }
    reports = {'usuario': usuario, 'depositos': depositos, 'saldos': saldos,
               'verificar_parceiros': verificar_parceiros, 'financeiro': financeiro,
               'top_clientes': top_clientes, 'recompensas_hoje': recompensas_hoje,
               'mensagem_sem_deposito': mensagem_sem_deposito}
    campaigns = {'reativar_pendentes': reativar_pendentes,
                 'confirmar_mensagem_leads': confirmar_mensagem_leads,
                 'confirmar_mensagem_sem_deposito': confirmar_mensagem_sem_deposito}
    commands.update({name: admin_background(callback) for name, callback in reports.items()})
    commands.update({name: admin_background(callback, campaign=True) for name, callback in campaigns.items()})
    for name, callback in commands.items():
        app.add_handler(CommandHandler(name, callback, filters=filters.ChatType.PRIVATE))
    callbacks = {
        'ja_criei_conta': ja_criei_conta, 'ja_tenho_conta': ja_tenho_conta,
        'receber_convite_canal': receber_convite_canal_callback,
        'falar_suporte': falar_suporte_callback, 'journey_optin': orientacoes,
        'menu_vip': vip.menu, 'criar_conta': vip.create_account,
        'verificar_novamente': vip.retry, 'corrigir_email': vip.ask_email,
        'confirmar_email': vip.confirm_email, 'ajuda_parceiro': vip.partner_help,
    }
    for name, callback in callbacks.items():
        app.add_handler(CallbackQueryHandler(private_callback(callback), pattern='^' + name + '$'))
    app.add_handler(CallbackQueryHandler(private_callback(support_topic_callback), pattern='^support_topic:(cadastro|canal|conta|outro)$'))
    app.add_handler(ChatJoinRequestHandler(vip.join_request))
    app.add_handler(ChatMemberHandler(acompanhar_entrada_canal, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.TEXT | filters.PHOTO) & ~filters.COMMAND, processar_texto))
    app.add_error_handler(erro_global)
    return app


def main():
    global JOURNEYS_READY
    garantir_instancia_unica()
    init_db()
    vip_store.init_schema()
    try:
        init_support_schema()
    except Exception:
        print("[suporte] Caixa de atendimento indisponível; bot principal mantido.")
    try:
        bot_journeys.init_schema()
        JOURNEYS_READY = True
    except Exception:
        print('[orientações] Orientações indisponíveis; bot principal mantido.')
    app = build_application()
    print("BOT RODANDO...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


vip = VipOnboarding(sys.modules[__name__])


if __name__ == "__main__":
    main()
