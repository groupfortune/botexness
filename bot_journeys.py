"""Opt-in orientation journeys used by the existing bot, never a second poller.

No historical subscriber is enrolled. A send is reserved in MySQL before the
network call. Sending/uncertain reservations stay locked across restarts.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import mysql.connector
import requests
from dotenv import load_dotenv

KEYS = ('welcome', 'cadastro', 'canal')
LABELS = {'welcome': 'Boas-vindas', 'cadastro': 'Ajuda com cadastro', 'canal': 'Acesso ao canal'}
FOOTER = '\n\nPara pausar, use /pausar_orientacoes ou peça atendimento com /suporte. Para sair, use /parar_orientacoes.'
PENDING_REPLIES = set()
DEFAULT_JOURNEYS = [
    {'key': 'welcome', 'label': LABELS['welcome'], 'steps': [
        {'delay_hours': 0, 'text': 'Olá! Estas são as orientações opcionais que você pediu. Use /start para consultar o menu e /suporte quando precisar de atendimento.'},
    ]},
    {'key': 'cadastro', 'label': LABELS['cadastro'], 'steps': [
        {'delay_hours': 24, 'text': 'Precisa de ajuda com seu cadastro? Abra /start e escolha a opção que corresponde à sua situação. Se já criou sua conta, siga a orientação do bot para consultar o vínculo. Não envie sua senha.'},
    ]},
    {'key': 'canal', 'label': LABELS['canal'], 'steps': [
        {'delay_hours': 24, 'text': 'Seu acesso consta como aprovado no bot. Para solicitar um convite individual, use /convite. Caso tenha dificuldade, use /suporte.'},
    ]},
]


def db():
    load_dotenv(Path(__file__).resolve().parent / '.env')
    conn = mysql.connector.connect(
        host=os.getenv('MYSQL_HOST', 'localhost'), port=int(os.getenv('MYSQL_PORT', '3306')),
        user=os.environ['MYSQL_USER'], password=os.getenv('MYSQL_PASSWORD', ''),
        database=os.getenv('MYSQL_DATABASE', 'botexness'), charset='utf8mb4', connection_timeout=10,
    )
    cur = conn.cursor()
    cur.execute("SET time_zone='+00:00'")
    cur.close()
    return conn


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_time(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if not value:
        return None
    return as_time(datetime.fromisoformat(str(value).replace('Z', '+00:00')))


def iso(value):
    parsed = as_time(value)
    return parsed.replace(tzinfo=timezone.utc).isoformat() if parsed else None


def day_start(now):
    local = as_time(now).replace(tzinfo=timezone.utc).astimezone(ZoneInfo('America/Sao_Paulo'))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)


def user_id(value):
    if not re.fullmatch(r'[1-9][0-9]{0,17}', str(value)):
        raise ValueError('Telegram ID inválido.')
    return int(value)


def default_config():
    return {'enabled': False, 'reviewed': False, 'version': 1, 'daily_cap': 20,
            'journeys': json.loads(json.dumps(DEFAULT_JOURNEYS))}


def init_schema():
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS journey_config (
            id INT PRIMARY KEY, document TEXT NOT NULL,
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
        cur.execute("""CREATE TABLE IF NOT EXISTS journey_subscriptions (
            telegram_id BIGINT PRIMARY KEY, status VARCHAR(16) NOT NULL,
            opt_in_at DATETIME(6) NOT NULL, resumed_at DATETIME(6) NOT NULL,
            last_reply_at DATETIME(6) NULL, pause_reason VARCHAR(32) NULL, last_checked_at DATETIME(6) NULL,
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            KEY journey_subscription_status(status,updated_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
        cur.execute("SHOW COLUMNS FROM journey_subscriptions LIKE 'last_checked_at'")
        if not cur.fetchone():
            cur.execute('ALTER TABLE journey_subscriptions ADD COLUMN last_checked_at DATETIME(6) NULL')
        cur.execute("""CREATE TABLE IF NOT EXISTS journey_attempts (
            id BIGINT PRIMARY KEY AUTO_INCREMENT, telegram_id BIGINT NOT NULL,
            journey_key VARCHAR(16) NOT NULL, step_no INT NOT NULL, config_version INT NOT NULL,
            delivery VARCHAR(16) NOT NULL, text TEXT NOT NULL,
            created_at DATETIME(6) NOT NULL, finished_at DATETIME(6) NULL,
            telegram_message_id BIGINT NULL, error VARCHAR(64) NULL,
            UNIQUE KEY journey_recipient_step(telegram_id,journey_key,step_no),
            KEY journey_daily_cap(created_at), KEY journey_recipient(telegram_id,id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
        cur.execute("SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('journey_config','journey_subscriptions','journey_attempts')")
        engines = cur.fetchall()
        if len(engines) != 3 or any(str(row[0]).lower() != 'innodb' for row in engines):
            raise ValueError('As tabelas de orientações precisam usar InnoDB. Os envios permanecem desativados.')
        cur.execute('INSERT IGNORE INTO journey_config(id,document) VALUES (1,%s)',
                    (json.dumps(default_config(), ensure_ascii=False),))
        conn.commit()
    finally:
        conn.close()


def read_config(cur, locked=False):
    cur.execute('SELECT document FROM journey_config WHERE id=1' + (' FOR UPDATE' if locked else ''))
    row = cur.fetchone()
    if not row:
        raise ValueError('As orientações ainda não foram instaladas no bot.')
    return json.loads(row['document'])


def validate_config(payload):
    cap = payload.get('daily_cap', 20)
    if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= 20:
        raise ValueError('O limite diário deve ser um número de 1 a 20.')
    source = payload.get('journeys')
    if not isinstance(source, list) or len(source) != len(KEYS):
        raise ValueError('Revise as três jornadas de orientação.')
    seen, journeys = set(), []
    for journey in source:
        if not isinstance(journey, dict) or journey.get('key') not in KEYS or journey['key'] in seen:
            raise ValueError('Jornada inválida ou repetida.')
        key, steps = journey['key'], journey.get('steps')
        seen.add(key)
        if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
            raise ValueError('Cada jornada precisa de uma a três etapas.')
        clean = []
        for step in steps:
            if not isinstance(step, dict):
                raise ValueError('Etapa inválida.')
            delay, text = step.get('delay_hours'), step.get('text')
            if isinstance(delay, bool) or not isinstance(delay, int) or not 0 <= delay <= 168:
                raise ValueError('O intervalo da etapa deve ser de 0 a 168 horas.')
            if not isinstance(text, str) or not text.strip() or len(text.strip()) > 1500 or '\x00' in text:
                raise ValueError('Cada texto deve ter de 1 a 1.500 caracteres.')
            clean.append({'delay_hours': delay, 'text': text.strip()})
        journeys.append({'key': key, 'label': LABELS[key], 'steps': clean})
    reviewed = payload.get('reviewed', False)
    if not isinstance(reviewed, bool):
        raise ValueError('Confirme se os textos foram revisados.')
    return {'daily_cap': cap, 'journeys': sorted(journeys, key=lambda j: KEYS.index(j['key'])), 'reviewed': reviewed}


def save_config(payload):
    clean = validate_config(payload)
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        old = read_config(cur, True)
        config = dict(clean, version=old['version'] + 1, enabled=False)
        cur.execute('UPDATE journey_config SET document=%s,updated_at=%s WHERE id=1',
                    (json.dumps(config, ensure_ascii=False), utcnow()))
        conn.commit()
        return {'ok': True, 'config': config}
    finally:
        conn.close()


def set_enabled(payload):
    enabled = payload.get('enabled')
    if not isinstance(enabled, bool):
        raise ValueError('Ativação inválida.')
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        config = read_config(cur, True)
        if enabled and (not config.get('reviewed') or payload.get('reviewed_version') != config['version']):
            raise ValueError('Revise e salve os textos atuais antes de ativar.')
        config['enabled'] = enabled
        cur.execute('UPDATE journey_config SET document=%s,updated_at=%s WHERE id=1',
                    (json.dumps(config, ensure_ascii=False), utcnow()))
        conn.commit()
        return {'ok': True, 'config': config}
    finally:
        conn.close()


def status(payload=None):
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        config = read_config(cur)
        cur.execute('SELECT status,COUNT(*) AS total FROM journey_subscriptions GROUP BY status')
        counts = {key: 0 for key in ('active', 'paused', 'unsubscribed', 'blocked')}
        for row in cur.fetchall():
            if row['status'] in counts:
                counts[row['status']] = row['total']
        counts['total'] = sum(counts.values())
        cur.execute("SELECT COUNT(*) AS total FROM journey_attempts WHERE delivery IN ('reserved','sending','uncertain')")
        counts['unresolved'] = cur.fetchone()['total']
        cur.execute('SELECT delivery,COUNT(*) AS total FROM journey_attempts WHERE created_at>=%s GROUP BY delivery', (day_start(utcnow()),))
        today = {row['delivery']: row['total'] for row in cur.fetchall()}
        counts['today_attempts'] = sum(today.values())
        counts['today_sent'] = today.get('sent', 0)
        cur.execute('SELECT journey_key,step_no,delivery,created_at,error FROM journey_attempts ORDER BY id DESC LIMIT 12')
        recent = cur.fetchall()
        for row in recent:
            row['created_at'] = iso(row['created_at'])
        return {'config': config, 'counts': counts, 'recent': recent}
    finally:
        conn.close()


def preview(payload):
    approved, in_channel = payload.get('approved', False), payload.get('in_channel', False)
    if not isinstance(approved, bool) or not isinstance(in_channel, bool):
        raise ValueError('Situação de prévia inválida.')
    if in_channel and not approved:
        raise ValueError('A prévia de acesso ao canal requer aprovação.')
    conn = db()
    try:
        config = read_config(conn.cursor(dictionary=True))
        target = 'cadastro' if not approved else ('canal' if not in_channel else None)
        messages = []
        for journey in config['journeys']:
            if journey['key'] not in ('welcome', target):
                continue
            for index, step in enumerate(journey['steps']):
                messages.append({'journey_key': journey['key'], 'label': LABELS[journey['key']], 'step_no': index + 1,
                                 'delay_hours': step['delay_hours'], 'text': step['text'] + FOOTER})
        return {'messages': messages, 'stage': target or 'completed', 'sends': False, 'enabled': config['enabled']}
    finally:
        conn.close()


def subscribe(telegram_id):
    """Only called from an explicit private bot opt-in, never exposed to SSH API."""
    tid, now = user_id(telegram_id), utcnow()
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute('SELECT telegram_id FROM journey_subscriptions WHERE telegram_id=%s FOR UPDATE', (tid,))
        if cur.fetchone():
            cur.execute("UPDATE journey_subscriptions SET status='active',resumed_at=%s,pause_reason=NULL,updated_at=%s WHERE telegram_id=%s", (now, now, tid))
        else:
            cur.execute("INSERT INTO journey_subscriptions(telegram_id,status,opt_in_at,resumed_at,updated_at) VALUES (%s,'active',%s,%s,%s)", (tid, now, now, now))
        conn.commit()
        PENDING_REPLIES.discard(tid)
        return {'ok': True, 'status': 'active'}
    finally:
        conn.close()


def pause_on_reply(telegram_id):
    tid, now = user_id(telegram_id), utcnow()
    PENDING_REPLIES.add(tid)
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE journey_subscriptions SET pause_reason=CASE WHEN status='active' THEN 'customer_reply' ELSE pause_reason END,status=CASE WHEN status='active' THEN 'paused' ELSE status END,last_reply_at=%s,updated_at=%s WHERE telegram_id=%s", (now, now, tid))
        conn.commit()
        PENDING_REPLIES.discard(tid)
    finally:
        conn.close()


def unsubscribe(telegram_id):
    tid, now = user_id(telegram_id), utcnow()
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE journey_subscriptions SET status='unsubscribed',last_reply_at=%s,pause_reason='customer_opt_out',updated_at=%s WHERE telegram_id=%s", (now, now, tid))
        conn.commit()
        PENDING_REPLIES.discard(tid)
        return {'ok': True, 'status': 'unsubscribed'}
    finally:
        conn.close()


def lead_state(cur, tid):
    cur.execute('SELECT telegram_id FROM usuarios_aprovados WHERE telegram_id=%s', (tid,))
    approved = bool(cur.fetchone())
    cur.execute('SELECT entrou_canal_at,saiu_canal_at,bot_bloqueado_at FROM leads_iniciados WHERE telegram_id=%s', (tid,))
    lead = cur.fetchone() or {}
    return {'approved': approved, 'in_channel': bool(lead.get('entrou_canal_at') and not lead.get('saiu_canal_at')),
            'blocked': bool(lead.get('bot_bloqueado_at'))}


def pending_step(config, subscriber, attempts, lead):
    """Shared timing rule for the sender and the read-only eligibility estimate."""
    clocks = [max(as_time(a['created_at']), as_time(a.get('finished_at')) or as_time(a['created_at'])) for a in attempts]
    previous = {(a['journey_key'], a['step_no']) for a in attempts}
    target = 'cadastro' if not lead.get('approved') else ('canal' if not lead.get('in_channel') else None)
    anchor = max([as_time(subscriber['resumed_at'])] + clocks)
    by_key = {journey['key']: journey for journey in config['journeys']}
    for key in ('welcome', target):
        if not key:
            continue
        for index, step in enumerate(by_key[key]['steps']):
            number = index + 1
            if (key, number) in previous:
                continue
            due_at = anchor + timedelta(hours=step['delay_hours'])
            if clocks:
                due_at = max(due_at, max(clocks) + timedelta(hours=24))
            return {'journey_key': key, 'step_no': number, 'text': step['text'] + FOOTER, 'due_at': due_at}
    return None


def select_step(config, subscriber, attempts, lead, now):
    """Pure eligibility check; recorded attempts are never retried automatically."""
    now = as_time(now)
    if not config.get('enabled') or not config.get('reviewed') or subscriber.get('status') != 'active' or lead.get('blocked'):
        return None
    if any(attempt['delivery'] in ('reserved', 'sending', 'uncertain') for attempt in attempts):
        return None
    step = pending_step(config, subscriber, attempts, lead)
    if not step or now < step['due_at']:
        return None
    return {key: value for key, value in step.items() if key != 'due_at'}


def next_orientation(config, subscriber, attempts, lead, now, today_attempts=0):
    """Describe eligibility without reserving, retrying, or promising a delivery."""
    now = as_time(now)
    result = {'state': None, 'reason': '', 'journey_key': None, 'step_no': None,
              'due_at': None, 'estimate': True}
    unresolved = next((attempt for attempt in reversed(attempts)
                       if attempt['delivery'] in ('reserved', 'sending', 'uncertain')), None)
    if unresolved:
        result.update(state=unresolved['delivery'], journey_key=unresolved['journey_key'],
                      step_no=unresolved['step_no'], reason={
                          'reserved': 'Há uma tentativa reservada aguardando conclusão. Novas orientações ficam bloqueadas enquanto ela não for concluída; esta consulta não envia nem reenvia mensagens.',
                          'sending': 'Uma tentativa está em processamento e aguarda confirmação. Não há reenvio automático.',
                          'uncertain': 'Uma tentativa anterior ficou sem confirmação. Novos envios estão bloqueados; não há reenvio automático.',
                      }[unresolved['delivery']])
        return result
    status = subscriber.get('status')
    if status == 'unsubscribed':
        result.update(state='unsubscribed', reason='O cliente cancelou as orientações. Apenas uma nova solicitação dele pode retomar a inscrição.')
    elif status == 'blocked' or lead.get('blocked'):
        result.update(state='blocked', reason='O bot consta como bloqueado para este cliente. Nenhuma orientação está prevista.')
    elif status != 'active':
        reasons = {'customer_reply': 'O cliente respondeu. Ele pode retomar com /orientacoes.',
                   'send_failed': 'A última tentativa foi recusada pelo Telegram; as orientações estão pausadas.',
                   'send_uncertain': 'A última tentativa ficou sem confirmação; não há reenvio automático.'}
        result.update(state='paused', reason=reasons.get(subscriber.get('pause_reason'), 'As orientações estão pausadas. O cliente pode retomar com /orientacoes.'))
    elif not config.get('enabled') or not config.get('reviewed'):
        result.update(state='disabled', reason='A inscrição está ativa, mas as jornadas estão desativadas ou aguardam revisão no painel. Nenhum envio está previsto.')
    else:
        candidate = pending_step(config, subscriber, attempts, lead)
        if not candidate:
            waiting = not lead.get('approved') or not lead.get('in_channel')
            result.update(state='waiting_stage' if waiting else 'completed', reason=(
                'Não há outra etapa disponível para a situação atual. Uma mudança no cadastro ou no acesso ao canal poderá tornar outra etapa aplicável.' if waiting else
                'Não há outra etapa aplicável à situação atual do cliente.'))
            return result
        due_at = candidate['due_at']
        capped = today_attempts >= config['daily_cap']
        if capped:
            local = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('America/Sao_Paulo'))
            tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            due_at = max(due_at, tomorrow.astimezone(timezone.utc).replace(tzinfo=None))
        result.update(state='ready' if due_at <= now else 'scheduled',
                      journey_key=candidate['journey_key'], step_no=candidate['step_no'], due_at=iso(due_at),
                      reason=('O limite geral de hoje foi atingido. Esta é a primeira elegibilidade estimada após o intervalo e a renovação do limite em Brasília; depende de nova verificação e disponibilidade.' if capped else
                              'Elegível na próxima verificação do bot, conforme limites, consentimento e situação do cliente. Não é um horário de envio garantido.' if due_at <= now else
                              'Primeira elegibilidade estimada após o intervalo e o limite de uma orientação a cada 24 horas. Depende de nova verificação, disponibilidade e situação do cliente.'))
    return result


def subscriber_filters(payload):
    query = payload.get('query', '')
    status = payload.get('status', 'all')
    offset, limit = payload.get('offset', 0), payload.get('limit', 30)
    if not isinstance(query, str) or len(query) > 80 or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in query):
        raise ValueError('A busca deve ter até 80 caracteres.')
    if status not in ('all', 'active', 'paused', 'unsubscribed', 'blocked'):
        raise ValueError('Situação de inscrição inválida.')
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 100000:
        raise ValueError('Página de inscrições inválida.')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 30:
        raise ValueError('O limite da lista deve ser de 1 a 30.')
    where, args = [], []
    if status != 'all':
        where.append('s.status=%s')
        args.append(status)
    if query.strip():
        # Treat wildcard characters as literal text while still parameterizing SQL.
        query = query.strip().replace('!', '!!').replace('%', '!%').replace('_', '!_')
        where.append("CONCAT_WS(' ',s.telegram_id,l.username,l.first_name,l.last_name,t.username,t.first_name,t.last_name) LIKE %s ESCAPE '!'")
        args.append('%' + query + '%')
    return where, args, offset, limit


SUBSCRIBER_JOINS = ''' FROM journey_subscriptions s
    LEFT JOIN leads_iniciados l ON l.telegram_id=s.telegram_id
    LEFT JOIN support_threads t ON t.telegram_id=s.telegram_id'''
SUBSCRIBER_COLUMNS = '''SELECT s.telegram_id,s.status,s.opt_in_at,s.resumed_at,s.last_reply_at,s.pause_reason,s.updated_at,
    COALESCE(NULLIF(l.username,''),t.username,'') AS username,
    COALESCE(NULLIF(l.first_name,''),t.first_name,'') AS first_name,
    COALESCE(NULLIF(l.last_name,''),t.last_name,'') AS last_name,
    (t.telegram_id IS NOT NULL) AS has_support_thread,
    l.entrou_canal_at,l.saiu_canal_at,l.bot_bloqueado_at,
    EXISTS(SELECT 1 FROM usuarios_aprovados a WHERE a.telegram_id=s.telegram_id) AS approved'''


def read_subscribers(payload, individual=False):
    """Bounded SELECT-only snapshot. Opening this view never changes consent."""
    if individual:
        tid = user_id(payload.get('telegram_id'))
        where, args, offset, limit = ['s.telegram_id=%s'], [tid], 0, 1
    else:
        where, args, offset, limit = subscriber_filters(payload)
    suffix = ' WHERE ' + ' AND '.join(where) if where else ''
    conn, now = db(), utcnow()
    try:
        conn.start_transaction(readonly=True)
        cur = conn.cursor(dictionary=True)
        config = read_config(cur)
        cur.execute('SELECT COUNT(*) AS total' + SUBSCRIBER_JOINS + suffix, tuple(args))
        total = int(cur.fetchone()['total'])
        cur.execute(SUBSCRIBER_COLUMNS + SUBSCRIBER_JOINS + suffix +
                    ' ORDER BY s.opt_in_at DESC,s.telegram_id DESC LIMIT %s OFFSET %s', tuple(args + [limit, offset]))
        rows = cur.fetchall()
        attempts_by_id = {int(row['telegram_id']): [] for row in rows}
        if rows:
            placeholders = ','.join(['%s'] * len(rows))
            cur.execute('SELECT telegram_id,journey_key,step_no,delivery,created_at,finished_at FROM journey_attempts WHERE telegram_id IN (' +
                        placeholders + ') ORDER BY telegram_id,id', tuple(attempts_by_id))
            for attempt in cur.fetchall():
                attempts_by_id[int(attempt['telegram_id'])].append(attempt)
        cur.execute('SELECT COUNT(*) AS total FROM journey_attempts WHERE created_at>=%s', (day_start(now),))
        today_attempts = int(cur.fetchone()['total'])
        people = []
        for row in rows:
            lead = {'approved': bool(row['approved']),
                    'in_channel': bool(row.get('entrou_canal_at') and not row.get('saiu_canal_at')),
                    'blocked': bool(row.get('bot_bloqueado_at'))}
            person = {key: row.get(key) or '' for key in ('first_name', 'last_name', 'username')}
            person.update(telegram_id=str(row['telegram_id']), status=row['status'],
                          pause_reason=row.get('pause_reason'), has_support_thread=bool(row['has_support_thread']),
                          next=next_orientation(config, row, attempts_by_id[int(row['telegram_id'])], lead, now, today_attempts))
            for key in ('opt_in_at', 'resumed_at', 'last_reply_at', 'updated_at'):
                person[key] = iso(row.get(key))
            people.append(person)
        result = {'as_of': iso(now), 'config_enabled': bool(config.get('enabled') and config.get('reviewed'))}
        if individual:
            result['person'] = people[0] if people else None
        else:
            result.update(items=people, total=total, offset=offset, limit=limit)
        return result
    finally:
        conn.close()


def subscribers(payload):
    return read_subscribers(payload)


def subscriber(payload):
    return read_subscribers(payload, individual=True)


def reserve_next(telegram_id, now=None):
    """Lock config then recipient, making caps atomic across overlapping workers."""
    tid, now = user_id(telegram_id), as_time(now) if now else utcnow()
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        config = read_config(cur, True)
        cur.execute('SELECT * FROM journey_subscriptions WHERE telegram_id=%s FOR UPDATE', (tid,))
        subscriber = cur.fetchone()
        if not subscriber:
            return None
        cur.execute('SELECT * FROM journey_attempts WHERE telegram_id=%s ORDER BY id', (tid,))
        attempts = cur.fetchall()
        step = select_step(config, subscriber, attempts, lead_state(cur, tid), now)
        if not step:
            return None
        cur.execute('SELECT COUNT(*) AS total FROM journey_attempts WHERE created_at>=%s', (day_start(now),))
        if cur.fetchone()['total'] >= config['daily_cap']:
            return None
        cur.execute("INSERT INTO journey_attempts(telegram_id,journey_key,step_no,config_version,delivery,text,created_at) VALUES (%s,%s,%s,%s,'reserved',%s,%s)",
                    (tid, step['journey_key'], step['step_no'], config['version'], step['text'], now))
        step.update(id=cur.lastrowid, telegram_id=tid, config_version=config['version'])
        conn.commit()
        return step
    finally:
        conn.close()


def preflight(attempt):
    """Freeze unsent reservations when config changes, a reply arrives or consent ends."""
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        config = read_config(cur, True)
        cur.execute('SELECT * FROM journey_subscriptions WHERE telegram_id=%s FOR UPDATE', (attempt['telegram_id'],))
        subscriber = cur.fetchone() or {}
        lead = lead_state(cur, attempt['telegram_id'])
        cur.execute('SELECT delivery FROM journey_attempts WHERE id=%s FOR UPDATE', (attempt['id'],))
        row = cur.fetchone() or {}
        allowed = bool(config.get('enabled') and config.get('reviewed') and config['version'] == attempt['config_version']
                       and subscriber.get('status') == 'active' and not lead['blocked'] and row.get('delivery') == 'reserved'
                       and attempt['telegram_id'] not in PENDING_REPLIES)
        # A customer who already joined should not receive the canal reminder;
        # approval similarly cancels a previously reserved cadastro reminder.
        allowed = allowed and not (attempt['journey_key'] == 'cadastro' and lead['approved'])
        allowed = allowed and not (attempt['journey_key'] == 'canal' and (not lead['approved'] or lead['in_channel']))
        if allowed:
            cur.execute("UPDATE journey_attempts SET delivery='sending' WHERE id=%s AND delivery='reserved'", (attempt['id'],))
        elif row.get('delivery') == 'reserved':
            cur.execute("UPDATE journey_attempts SET delivery='cancelled',finished_at=%s,error='changed_before_send' WHERE id=%s", (utcnow(), attempt['id']))
        conn.commit()
        return allowed
    finally:
        conn.close()


def deliver_reserved(attempt):
    if not preflight(attempt):
        return 'cancelled'
    delivery, error, mid, blocked = 'uncertain', 'confirmation_missing', None, False
    try:
        response = requests.post('https://api.telegram.org/bot' + os.environ['TOKEN'] + '/sendMessage',
                                 json={'chat_id': attempt['telegram_id'], 'text': attempt['text']},
                                 timeout=(8, 20), allow_redirects=False)
        result = response.json()
        message = result.get('result') if isinstance(result, dict) else None
        if response.status_code == 200 and result.get('ok') is True and isinstance(message, dict) \
                and isinstance(message.get('message_id'), int) and str(message.get('chat', {}).get('id')) == str(attempt['telegram_id']):
            delivery, error, mid = 'sent', None, message['message_id']
        elif isinstance(result, dict) and result.get('ok') is False and response.status_code in (400, 401, 403, 404, 429):
            delivery, error = 'failed', 'telegram_rejected'
            blocked = response.status_code == 403
    except Exception:
        # Never log transport exceptions: URLs can contain the bot token.
        pass
    conn = db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE journey_attempts SET delivery=%s,finished_at=%s,telegram_message_id=%s,error=%s WHERE id=%s AND delivery='sending'",
                    (delivery, utcnow(), mid, error, attempt['id']))
        if delivery != 'sent':
            cur.execute("UPDATE journey_subscriptions SET status=%s,pause_reason=%s,updated_at=%s WHERE telegram_id=%s AND status='active'",
                        ('blocked' if blocked else 'paused', 'telegram_blocked' if blocked else 'send_' + delivery, utcnow(), attempt['telegram_id']))
        conn.commit()
    finally:
        conn.close()
    return delivery


def run_tick():
    """Small bounded batch inside the already-running bot process."""
    for tid in list(PENDING_REPLIES):
        pause_on_reply(tid)
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        config = read_config(cur)
        if not config.get('enabled') or not config.get('reviewed'):
            return {'attempted': 0}
        cur.execute('SELECT COUNT(*) AS total FROM journey_attempts WHERE created_at>=%s', (day_start(utcnow()),))
        if cur.fetchone()['total'] >= config['daily_cap']:
            return {'attempted': 0}
        # Round-robin inspections avoid delayed/completed subscriptions starving
        # new subscribers. Reservations still recheck all limits under locks.
        cur.execute("""SELECT s.telegram_id FROM journey_subscriptions s WHERE s.status='active'
            AND NOT EXISTS (SELECT 1 FROM journey_attempts a WHERE a.telegram_id=s.telegram_id
                AND (a.delivery IN ('reserved','sending','uncertain') OR a.created_at>%s))
            ORDER BY s.last_checked_at,s.updated_at,s.telegram_id LIMIT 100""", (utcnow() - timedelta(hours=24),))
        candidates = [row['telegram_id'] for row in cur.fetchall()]
        for tid in candidates:
            cur.execute('UPDATE journey_subscriptions SET last_checked_at=%s WHERE telegram_id=%s', (utcnow(), tid))
        conn.commit()
    finally:
        conn.close()
    count = 0
    for tid in candidates:
        attempt = reserve_next(tid)
        if not attempt:
            continue
        deliver_reserved(attempt)
        count += 1
        if count >= 5:
            break
    return {'attempted': count}


def execute(action, payload):
    # No subscription or send action is exposed to the operator bridge.
    actions = {'status': status, 'config': status, 'save_config': save_config,
               'subscribers': subscribers, 'subscriber': subscriber,
               'preview': preview, 'set_enabled': set_enabled}
    if action not in actions or not isinstance(payload, dict):
        raise ValueError('Operação de orientações inválida.')
    if action not in ('subscribers', 'subscriber'):
        init_schema()
    return actions[action](payload)
