"""Regras do cadastro VIP, independentes de Telegram, MySQL e rede."""
import re

WHATSAPP_SUPPORT_URL = 'https://wa.me/5547984727713'

EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}$")
EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}")
ACCOUNT_ACTIONS = frozenset({
    'menu_vip', 'criar_conta', 'ja_criei_conta', 'ja_tenho_conta',
    'receber_convite_canal', 'verificar_novamente', 'corrigir_email',
    'confirmar_email', 'ajuda_parceiro',
})


def normalize_email(text, allow_sentence=False):
    value = (text or '').strip().lower()
    if len(value) <= 254 and EMAIL.fullmatch(value):
        return value
    if allow_sentence:
        matches = EMAIL_IN_TEXT.findall(value)
        if len(matches) == 1 and len(matches[0]) <= 254 and EMAIL.fullmatch(matches[0]):
            return matches[0]
    return None


def truth(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().lower()
        if value in {'true', '1', 'yes', 'sim', 'active', 'approved', 'vinculado'}:
            return True
        if value in {'false', '0', 'no', 'não', 'nao', 'inactive', 'rejected', 'nao_vinculado'}:
            return False
    if isinstance(value, dict):
        flags = [truth(value[key]) for key in ('affiliation', 'is_affiliated', 'affiliated', 'status', 'approved', 'active') if key in value]
        if False in flags:
            return False
        if True in flags:
            return True
    return None


def affiliation_status(data):
    if not isinstance(data, dict):
        return 'erro'
    flags = [truth(data[key]) for key in ('affiliation', 'is_affiliated', 'affiliated', 'partner_affiliation') if key in data]
    # Uma negativa explicita nunca e substituida pela mera existencia de UID.
    if False in flags:
        return 'nao_vinculado'
    if True in flags:
        return 'vinculado'
    if flags:
        return 'erro'
    uid = data.get('client_uid')
    if isinstance(uid, str) and uid.strip():
        return 'vinculado'
    return 'erro'


def same_uid(first, second):
    first, second = str(first or '').lower(), str(second or '').lower()
    if not first or not second:
        return False
    if first == second:
        return True
    return ((bool(re.fullmatch(r'[0-9a-f]{8}', first)) and second.startswith(first + '-'))
            or (bool(re.fullmatch(r'[0-9a-f]{8}', second)) and first.startswith(second + '-')))


def member_is_present(member):
    return member.status in {'member', 'administrator', 'creator'} or (
        member.status == 'restricted' and bool(getattr(member, 'is_member', False)))


def is_progress_action(text='', callback=None):
    if callback:
        return callback in ACCOUNT_ACTIONS
    command = (text or '').split(maxsplit=1)[0].split('@')[0].lower() if (text or '').strip() else ''
    return command in {'/start', '/convite', '/orientacoes'} or bool(normalize_email(text))
