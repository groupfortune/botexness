import os

import requests
from dotenv import load_dotenv


load_dotenv()

BASE_URL = "https://my.exnessaffiliates.com"
REQUEST_TIMEOUT = 20


def headers(token=None):
    result = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "bot-felipe-exness/1.0",
    }
    if token:
        result["Authorization"] = f"JWT {token}"
    return result


def compact_response(response):
    print("status:", response.status_code)
    print("content-type:", response.headers.get("content-type"))
    # Respostas de login podem conter JWT; relatorios podem conter dados pessoais.
    # O diagnostico mostra apenas o formato, nunca valores da resposta.
    try:
        data = response.json()
        print("campos:", ', '.join(sorted(data)) if isinstance(data, dict) else type(data).__name__)
    except (ValueError, TypeError):
        print("formato: resposta não JSON")
    print()


def login():
    response = requests.post(
        f"{BASE_URL}/api/v2/auth/",
        json={
            "login": os.getenv("EXNESS_EMAIL"),
            "password": os.getenv("EXNESS_PASSWORD"),
        },
        headers=headers(),
        timeout=REQUEST_TIMEOUT,
    )
    print("== LOGIN ==")
    compact_response(response)
    response.raise_for_status()
    return response.json()["token"]


def test_get(token, label, params):
    print(f"== {label} ==")
    response = requests.get(
        f"{BASE_URL}/api/v2/reports/clients/",
        params=params,
        headers=headers(token),
        timeout=REQUEST_TIMEOUT,
    )
    print("url:", response.url)
    compact_response(response)


def main():
    token = login()
    client_uid = os.getenv("DEBUG_CLIENT_UID")

    test_get(token, "reports clients sem filtro", {"limit": 5, "offset": 0})

    if client_uid:
        test_get(token, "reports clients com client_uid string", {
            "limit": 5,
            "offset": 0,
            "client_uid": client_uid,
        })
        test_get(token, "reports clients com client_uid array", [
            ("limit", 5),
            ("offset", 0),
            ("client_uid", client_uid),
        ])
    else:
        print("Defina DEBUG_CLIENT_UID no .env para testar um cliente especifico.")


if __name__ == "__main__":
    main()
