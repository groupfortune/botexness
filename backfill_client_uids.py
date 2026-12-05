import argparse
import os
import time

import mysql.connector
import requests
from dotenv import load_dotenv
from vip_flow import affiliation_status
import vip_store


load_dotenv()

EXNESS_EMAIL = os.getenv("EXNESS_EMAIL")
EXNESS_PASSWORD = os.getenv("EXNESS_PASSWORD")

BASE_URL = "https://my.exnessaffiliates.com"
REQUEST_TIMEOUT = 15
TOKEN_TTL = 1500

token_cache = None
token_expiry = 0


def get_db():
    return mysql.connector.connect(
        host=os.getenv("MYSQL_HOST", "localhost"),
        port=int(os.getenv("MYSQL_PORT", 3306)),
        user=os.getenv("MYSQL_USER", "root"),
        password=os.getenv("MYSQL_PASSWORD", ""),
        database=os.getenv("MYSQL_DATABASE", "botexness")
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


def login_exness(force=False):
    global token_cache, token_expiry

    if token_cache and not force and time.time() < token_expiry:
        return token_cache

    response = requests.post(
        f"{BASE_URL}/api/v2/auth/",
        json={"login": EXNESS_EMAIL, "password": EXNESS_PASSWORD},
        timeout=REQUEST_TIMEOUT
    )

    if response.status_code != 200:
        print("Erro login:", response.status_code, response.text)
        token_cache = None
        token_expiry = 0
        return None

    data = response.json()
    token_cache = data.get("token")
    token_expiry = time.time() + TOKEN_TTL
    return token_cache


def chamar_api_afiliado(email, token):
    return requests.post(
        f"{BASE_URL}/api/partner/affiliation/",
        json={"email": email},
        headers={"Authorization": f"JWT {token}"},
        timeout=REQUEST_TIMEOUT
    )


def verificar_afiliado(email):
    global token_cache, token_expiry

    token = login_exness()
    if not token:
        return None

    response = chamar_api_afiliado(email, token)

    if response.status_code == 401:
        token_cache = None
        token_expiry = 0
        token = login_exness(force=True)
        if not token:
            return None
        response = chamar_api_afiliado(email, token)

    if response.status_code != 200:
        print("Erro verificacao:", response.status_code, response.text)
        return None

    data = response.json()
    if affiliation_status(data) != 'vinculado':
        return None

    return data


def buscar_usuarios_sem_client_uid(limit=None):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    sql = """
        SELECT telegram_id, email
        FROM usuarios_aprovados
        WHERE client_uid IS NULL OR client_uid = ''
        ORDER BY aprovado_em ASC
    """
    params = ()

    if limit:
        sql += " LIMIT %s"
        params = (limit,)

    cursor.execute(sql, params)
    usuarios = cursor.fetchall()
    cursor.close()
    conn.close()
    return usuarios


def atualizar_client_uid(telegram_id, client_uid):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT email FROM usuarios_aprovados WHERE telegram_id=%s', (telegram_id,))
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    if row:
        vip_store.approve(telegram_id, row[0], client_uid)


def main():
    parser = argparse.ArgumentParser(
        description="Preenche client_uid dos usuarios aprovados antigos usando a API da Exness."
    )
    parser.add_argument("--dry-run", action="store_true", help="Consulta sem salvar no banco.")
    parser.add_argument("--limit", type=int, help="Limita a quantidade de usuarios processados.")
    parser.add_argument("--sleep", type=float, default=0.5, help="Pausa entre consultas para evitar rate limit.")
    args = parser.parse_args()

    if not args.dry_run:
        init_db()
    usuarios = buscar_usuarios_sem_client_uid(args.limit)

    if not usuarios:
        print("Nenhum usuario sem client_uid encontrado.")
        return

    print(f"Usuarios para processar: {len(usuarios)}")
    if args.dry_run:
        print("Modo dry-run: nada sera salvo no banco.")

    atualizados = 0
    sem_vinculo = 0
    sem_client_uid = 0
    erros = 0

    for index, usuario in enumerate(usuarios, start=1):
        telegram_id = usuario["telegram_id"]
        email = usuario["email"]
        print(f"[{index}/{len(usuarios)}] Consultando {email}...")

        try:
            dados = verificar_afiliado(email)
        except Exception as exc:
            erros += 1
            print(f"  Erro inesperado: {exc}")
            continue

        if not dados:
            sem_vinculo += 1
            print("  Nao vinculado ou API sem resposta.")
        elif not dados.get("client_uid"):
            sem_client_uid += 1
            print("  Vinculado, mas resposta veio sem client_uid.")
        else:
            client_uid = dados["client_uid"]
            if not args.dry_run:
                try:
                    atualizar_client_uid(telegram_id, client_uid)
                except vip_store.AccountAlreadyLinked:
                    erros += 1
                    print('  Identificador já associado a outro cadastro; revisar com o suporte.')
                    continue
            atualizados += 1
            print(f"  client_uid encontrado: {client_uid}")

        if args.sleep:
            time.sleep(args.sleep)

    print("\nResumo:")
    print(f"Atualizados: {atualizados}")
    print(f"Sem vinculo/API sem resposta: {sem_vinculo}")
    print(f"Sem client_uid na resposta: {sem_client_uid}")
    print(f"Erros inesperados: {erros}")


if __name__ == "__main__":
    main()
