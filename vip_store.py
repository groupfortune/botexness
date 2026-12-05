"""Estado persistente do cadastro, eventos e convites associados ao Telegram."""
from datetime import timezone

from support_store import db
from vip_flow import same_uid


class AccountAlreadyLinked(ValueError):
    pass


def init_schema():
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS vip_states (
            telegram_id BIGINT PRIMARY KEY, mode VARCHAR(24) NOT NULL DEFAULT 'menu',
            validation_status VARCHAR(24) NULL, checked_at DATETIME(6) NULL,
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        cur.execute("""CREATE TABLE IF NOT EXISTS vip_events (
            id BIGINT PRIMARY KEY AUTO_INCREMENT, telegram_id BIGINT NOT NULL,
            kind VARCHAR(32) NOT NULL, event_key VARCHAR(100) NULL,
            source VARCHAR(60) NOT NULL, created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            UNIQUE KEY vip_event_once(telegram_id,kind,event_key),
            KEY vip_event_period(created_at,kind), KEY vip_event_person(telegram_id,created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        cur.execute("""CREATE TABLE IF NOT EXISTS vip_invites (
            invite_link VARCHAR(255) PRIMARY KEY, telegram_id BIGINT NOT NULL,
            expires_at DATETIME(6) NOT NULL, consumed_at DATETIME(6) NULL,
            created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            KEY vip_invite_person(telegram_id,expires_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        conn.commit()
    finally:
        conn.close()


def state(telegram_id):
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("""SELECT l.ultimo_email,l.ja_criei_at,l.entrou_canal_at,l.saiu_canal_at,
            u.telegram_id IS NOT NULL AS approved,
            COALESCE(s.mode,'menu') AS mode,s.validation_status,s.checked_at
            FROM (SELECT %s AS telegram_id) person
            LEFT JOIN leads_iniciados l ON l.telegram_id=person.telegram_id
            LEFT JOIN usuarios_aprovados u ON u.telegram_id=person.telegram_id
            LEFT JOIN vip_states s ON s.telegram_id=person.telegram_id""", (telegram_id,))
        return cur.fetchone()
    finally:
        conn.close()


def set_mode(telegram_id, mode):
    if mode not in {'menu', 'email', 'retry', 'support'}:
        raise ValueError('Etapa inválida.')
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO vip_states(telegram_id,mode) VALUES (%s,%s)
            ON DUPLICATE KEY UPDATE mode=VALUES(mode),updated_at=UTC_TIMESTAMP(6)""", (telegram_id, mode))
        conn.commit()
    finally:
        conn.close()


def validation(telegram_id, result):
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO vip_states(telegram_id,mode,validation_status,checked_at)
            VALUES (%s,'retry',%s,UTC_TIMESTAMP(6)) ON DUPLICATE KEY UPDATE
            mode=IF(mode='support','support','retry'),validation_status=VALUES(validation_status),checked_at=UTC_TIMESTAMP(6),updated_at=UTC_TIMESTAMP(6)""", (telegram_id, result))
        conn.commit()
    finally:
        conn.close()


def event(telegram_id, kind, key=None):
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT IGNORE INTO vip_events(telegram_id,kind,event_key,source)
            SELECT %s,%s,%s,COALESCE(l.source_first,'direto') FROM (SELECT 1) person
            LEFT JOIN leads_iniciados l ON l.telegram_id=%s""", (telegram_id, kind, key, telegram_id))
        conn.commit()
    finally:
        conn.close()


def approve(telegram_id, email, client_uid=None):
    """Serializa novas aprovacoes sem apagar duplicatas historicas."""
    conn = db()
    locked = False
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT GET_LOCK('botexness_vip_approval',10) AS acquired")
        locked = bool(cur.fetchone()['acquired'])
        if not locked:
            raise RuntimeError('Validação ocupada. Tente novamente.')
        cur.execute('SELECT telegram_id,email,client_uid FROM usuarios_aprovados WHERE telegram_id<>%s', (telegram_id,))
        for existing in cur.fetchall():
            if existing['email'].strip().lower() == email.strip().lower() or same_uid(existing['client_uid'], client_uid):
                raise AccountAlreadyLinked('Esta conta já possui um acesso cadastrado. O suporte pode ajudar a atualizar seu Telegram.')
        cur.execute("""INSERT INTO usuarios_aprovados(telegram_id,email,client_uid) VALUES (%s,%s,%s)
            ON DUPLICATE KEY UPDATE email=VALUES(email),client_uid=COALESCE(VALUES(client_uid),client_uid)""", (telegram_id, email, client_uid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            if locked:
                cur.execute("SELECT RELEASE_LOCK('botexness_vip_approval')")
                cur.fetchone()
        finally:
            conn.close()


def save_invite(link, telegram_id, expires_at):
    conn = db()
    try:
        cur = conn.cursor()
        expires = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
        cur.execute('INSERT INTO vip_invites(invite_link,telegram_id,expires_at) VALUES (%s,%s,%s)', (link, telegram_id, expires))
        conn.commit()
    finally:
        conn.close()


def invite(link):
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute('SELECT telegram_id,expires_at,consumed_at FROM vip_invites WHERE invite_link=%s', (link,))
        return cur.fetchone()
    finally:
        conn.close()


def active_invite(telegram_id):
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT invite_link FROM vip_invites WHERE telegram_id=%s
            AND consumed_at IS NULL AND expires_at>UTC_TIMESTAMP(6)
            ORDER BY created_at DESC LIMIT 1""", (telegram_id,))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def consume_invite(link):
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute('UPDATE vip_invites SET consumed_at=UTC_TIMESTAMP(6) WHERE invite_link=%s AND consumed_at IS NULL', (link,))
        conn.commit()
    finally:
        conn.close()


def funnel(days=30):
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("""SELECT COUNT(*) AS started,SUM(l.email_enviado_at IS NOT NULL) AS email,
            SUM(u.telegram_id IS NOT NULL) AS approved,
            SUM(l.entrou_canal_at IS NOT NULL AND l.saiu_canal_at IS NULL) AS entered
            FROM leads_iniciados l LEFT JOIN usuarios_aprovados u ON u.telegram_id=l.telegram_id
            WHERE l.started_at>=UTC_TIMESTAMP()-INTERVAL %s DAY""", (days,))
        counts = cur.fetchone()
        cur.execute("""SELECT source,kind,COUNT(DISTINCT telegram_id) AS people FROM vip_events
            WHERE created_at>=UTC_TIMESTAMP()-INTERVAL %s DAY GROUP BY source,kind ORDER BY source,kind""", (days,))
        events = cur.fetchall()
        cur.execute('SELECT MIN(created_at) AS since FROM vip_events')
        return {'counts': counts, 'events': events, 'since': cur.fetchone()['since']}
    finally:
        conn.close()
